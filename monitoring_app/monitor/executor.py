"""One executor process = one paper book, driven by the data service's hub (F-122).

    python executor.py ladder     # the averaging ladder (paper.PaperBook), unchanged rule
    python executor.py hold       # the hold book (hold.HoldBook, F-126): bid/ask fills, time exit

The executor never talks to Dhan and cannot place an order: it receives the 5m
scan card and the F&O ticks from the hub, applies them to its book, and sends
back the legs it holds (so the data service keeps them subscribed) and its book
snapshot (for the UI).

Feed safety: the book is told the feed is DOWN when the hub says so, when the
hub connection drops, or when no heartbeat has arrived for `HB_TIMEOUT_S` --
an exit cannot be watched without ticks, so it is recorded as a GAP and new
entries are refused until it is back.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import date, datetime
from typing import Any

from .config import Settings, load_params
from .engine import now_ist
from .hold import HoldBook, HoldConfig
from .hub import HubClient, card_from_wire, chain_from_wire, dumps
from .paper import PaperBook, PaperConfig

HB_TIMEOUT_S = 5.0
KINDS = ("ladder", "hold")


def ladder_config(s: Settings, cfg: dict[str, Any]) -> PaperConfig:
    """Identical to the engine's `_paper_config` -- the ladder rule does not change."""
    lad = cfg.get("ladder") or {}
    return PaperConfig(
        lots=s.paper_lots or int(lad.get("lots", 10)),
        lot_size=int(cfg["indices"][s.underlying]["lot_size"]),
        target_pts=s.paper_target_pts,
        stop_pts=s.paper_stop_pts,
        max_adds=s.paper_max_adds,
        strike_selection=str(lad.get("strike_selection", "atm")),
        last_entry=s.paper_last_entry,
        eod_flat=s.paper_eod_flat,
    )


def hold_config(s: Settings, cfg: dict[str, Any]) -> HoldConfig:
    """Same leg, lots, entry window and EOD as the ladder; only the exit and the fills differ."""
    lad = cfg.get("ladder") or {}
    return HoldConfig(
        lots=s.hold_lots or int(lad.get("lots", 10)),
        lot_size=int(cfg["indices"][s.underlying]["lot_size"]),
        stop_pts=s.hold_stop_pts,
        hold_minutes=s.hold_minutes,
        strike_selection=str(lad.get("strike_selection", "atm")),
        last_entry=s.paper_last_entry,
        eod_flat=s.paper_eod_flat,
    )


Book = PaperBook | HoldBook


class Executor:
    def __init__(self, kind: str, settings: Settings | None = None, client: HubClient | None = None,
                 now: Any = now_ist) -> None:
        if kind not in KINDS:
            raise ValueError(f"executor kind must be one of {KINDS}, not {kind!r}")
        self.kind = kind
        self.s = settings or Settings.from_env()
        self.cfg = load_params(self.s)
        self._now = now
        self.client = client or HubClient("executor", kind, port=self.s.hub_port)
        self.book_cfg: PaperConfig | HoldConfig = (
            ladder_config(self.s, self.cfg) if kind == "ladder" else hold_config(self.s, self.cfg))
        self.book: Book = self._new_book(self._now().date())
        self.last_hb: datetime | None = None
        self.feed_up: bool | None = None
        self._holds: list[str] = []

    def _new_book(self, day: date) -> Book:
        if isinstance(self.book_cfg, PaperConfig):
            return PaperBook(self.book_cfg, self.s.paper_log_dir, day, now=self._now)
        return HoldBook(self.book_cfg, self.s.paper_log_dir, day, now=self._now)

    def held(self) -> list[str]:
        b = self.book
        if isinstance(b, HoldBook):
            return b.held_sids()
        held = [b.ladder.security_id] if b.ladder.is_open() else []
        # an armed dip watch (F-123) needs its leg's ticks even if ATM moves away
        return [*held, b.dip.armed.sid] if b.dip.armed is not None else held

    # -- message handling (synchronous: the book is not async) -------------

    def handle(self, msg: dict[str, Any]) -> None:
        kind = msg.get("type")
        if kind == "tick":
            sid, ts, ltp = str(msg["sid"]), datetime.fromisoformat(msg["ts"]), float(msg["ltp"])
            if isinstance(self.book, HoldBook):
                self.book.on_tick(sid, ts, ltp, msg.get("bid"), msg.get("ask"))
            else:
                self.book.on_tick(sid, ts, ltp)
        elif kind == "hb":
            self.last_hb = self._now()
            self._set_feed(bool(msg.get("feed")))
        elif kind == "scan":
            slot = datetime.fromisoformat(msg["slot"])
            if slot.date() != self.book.day:
                self._roll(slot.date())
            self.book.on_scan(slot, card_from_wire(msg["card"]), chain_from_wire(msg.get("chain") or {}),
                              float(msg["step"]), msg.get("timing"))
        elif kind == "scan_failed":
            self.book.run.write(str(msg.get("event")), level="warning",
                                **{k: v for k, v in msg.items() if k not in ("type", "event")})
        elif kind == "down":
            self.last_hb = None
            self._set_feed(False)

    def tick_clock(self) -> None:
        """Once a second: heartbeat watchdog, EOD flatten, day roll."""
        now = self._now()
        if self.last_hb is not None and (now - self.last_hb).total_seconds() > HB_TIMEOUT_S:
            self.book.run.write("hub heartbeat lost", level="warning", seconds=round((now - self.last_hb).total_seconds(), 1))
            self.last_hb = None
            self._set_feed(False)
        if now.date() != self.book.day:
            self._roll(now.date())
        cfg = self.book_cfg
        if not self.book.flattened and now.weekday() < 5 and now.time() >= cfg.eod_flat:
            self.book.eod()

    def _set_feed(self, up: bool) -> None:
        self.feed_up = up
        self.book.on_feed(up)

    def _roll(self, day: date) -> None:
        self.book.close()
        self.book = self._new_book(day)
        if self.feed_up is not None:
            self.book.on_feed(self.feed_up)

    # -- process loop ------------------------------------------------------

    async def _sync_holds(self) -> None:
        want = self.held()
        if want != self._holds:
            self._holds = want
            await self.client.hold(want)

    async def _consume(self) -> None:
        async for msg in self.client.messages():
            self.handle(msg)
            if msg.get("type") in ("scan", "tick"):
                await self._sync_holds()

    async def _clock(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            self.tick_clock()
            await self._sync_holds()
            # snapshot through dumps(): dataclasses (trades) become plain dicts
            await self.client.send({"type": "book", "name": self.kind,
                                    "snapshot": _jsonable(self.book.snapshot())})

    async def run(self) -> None:
        self.book.run.write("executor start", kind=self.kind, hub=self.client.url)
        try:
            await asyncio.gather(self._consume(), self._clock())
        finally:
            with contextlib.suppress(Exception):
                self.book.run.write("executor stop", kind=self.kind)
                self.book.close()


def _jsonable(d: dict[str, Any]) -> dict[str, Any]:
    return dict(json.loads(dumps(d)))
