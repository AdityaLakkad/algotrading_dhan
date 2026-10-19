"""The tick-driven averaging ladder -- a second paper book (operator, 2026-09-29).

Same rule as `paper_ladder` (+Rs3 / -Rs8 off the running average, 3 adds, the
4th stop flat, one position at a time, opened on the same ENTER cards), but it
watches the held leg's **live feed price** instead of its closed 5-minute
candles. It exists to measure one question: does exiting on the tick beat
exiting on the 5m close? The 5m book is unchanged and runs beside it.

**This is a documented exception to GUARDRAILS.md I5** ("stops evaluate on 5m
close, never tick"), granted by the operator for this PAPER book only -- see
FINDINGS.md F-118. It never touches `OrderManager` or a broker. The live stop
evaluator is untouched and still sees only `BarClose(5m)`.

Decisions the operator left open, taken here and recorded in F-118:

* **Touch.** A level is hit by the first tick at or through it -- the tick-level
  reading of the manual's own candle rule (candle high >= target means some tick
  touched it). Every tick is evaluated, which is at least once a second.
* **Fill prices use the 5m book's convention** (TARGET at the target, ADD at the
  stop, final STOP at the stop), so the two books differ only in *when* they
  look. The tick that actually triggered is written to `note`, so gap slippage
  stays visible rather than being silently absorbed.
* **One event per tick.** After an add, the re-struck levels apply from the
  next tick.
* Ticks timestamped at or before the entry are ignored -- no look-back.

Prices are never invented: a leg with no security id, or outside the feed's
subscription, is REFUSED; a flatten with no tick ever seen is REFUSED; a feed
gap or a dead feed is written to the log as its own row.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from algoframework.core.contracts import Decision, Snapshot
from algoframework.execution.paper_ladder import (
    Ladder,
    LadderConfig,
    LadderCsvWriter,
    LadderEvent,
)


class TickLadder(Ladder):
    """`Ladder`, stepped by feed prices instead of candles. Pure: no I/O, no clock."""

    def on_price(self, ts: datetime, price: float) -> LadderEvent | None:
        if not self.is_open():
            return None
        if self._last_ts is not None and ts <= self._last_ts:
            return None
        self._last_ts = ts
        target, stop = self.target, self.stop
        assert target is not None and stop is not None
        seen = f"tick {round(price, 2)}"
        if price >= target:
            return self._close(ts, target, "TARGET", seen)
        if price <= stop:
            if self.adds_used < self._cfg.max_adds:
                ev = self._add(ts, stop)
                return _with_note(ev, f"{ev.note}; {seen}")
            return self._close(
                ts, stop, "STOP", f"stop #{self._cfg.max_adds + 1} -- ladder exhausted; {seen}"
            )
        return None


def _with_note(ev: LadderEvent, note: str) -> LadderEvent:
    return LadderEvent(
        ts=ev.ts,
        event=ev.event,
        side=ev.side,
        strike=ev.strike,
        price=ev.price,
        lots=ev.lots,
        total_lots=ev.total_lots,
        avg_entry=ev.avg_entry,
        target=ev.target,
        stop=ev.stop,
        adds_used=ev.adds_used,
        pnl_rupees=ev.pnl_rupees,
        note=note,
    )


class TickLadderBook:
    """Drives `TickLadder` from two directions, under one lock.

    The scan loop calls `on_card` (entries) and `flatten` (session end); the
    tick pump calls `on_tick`, `on_gap` and `on_feed_down`. Every event is
    written to the CSV and handed to `on_event` (the structured logger).
    """

    def __init__(
        self,
        cfg: LadderConfig,
        lot_size: int,
        writer: LadderCsvWriter,
        *,
        on_event: Callable[[LadderEvent], None] | None = None,
    ) -> None:
        self._ladder = TickLadder(cfg, lot_size)
        self._writer = writer
        self._on_event = on_event
        self._lock = threading.Lock()
        self._subscribed: frozenset[str] | None = None
        self._feed_down: str | None = None
        self._sid: str | None = None
        self._last_price: float | None = None
        self._last_price_ts: datetime | None = None
        self.events: list[LadderEvent] = []

    @property
    def ladder(self) -> TickLadder:
        return self._ladder

    # -- feed state ------------------------------------------------------

    def set_subscription(self, security_ids: frozenset[str]) -> None:
        with self._lock:
            self._subscribed = security_ids

    def on_feed_down(self, ts: datetime, reason: str) -> None:
        """The feed is gone for the rest of the session. The book is now blind."""
        with self._lock:
            if self._feed_down is not None:
                return
            self._feed_down = reason
            self._emit(self._info(ts, "FEED_DOWN", f"tick feed lost: {reason}"))

    def on_gap(self, ts: datetime, seconds: float | None, reason: str) -> None:
        """A reconnect gap. Only logged while a position is open -- that is when
        a touch inside the gap could have been missed."""
        with self._lock:
            if self._ladder.is_open():
                length = "unknown length" if seconds is None else f"{seconds:.1f}s"
                self._emit(self._info(ts, "GAP", f"feed gap {length} ({reason}) -- touches missed"))

    # -- the two drivers -------------------------------------------------

    def on_card(self, snap: Snapshot, decision: Decision) -> LadderEvent | None:
        with self._lock:
            if self._ladder.is_open():
                return None
            if str(decision.reasoning.get("verdict", "")) != "ENTER":
                return None
            ev = self._open(snap, decision)
            if ev is not None:
                self._emit(ev)
            return ev

    def on_tick(self, security_id: str, ts: datetime, price: float) -> LadderEvent | None:
        with self._lock:
            if self._sid is None or security_id != self._sid or not self._ladder.is_open():
                return None
            self._last_price, self._last_price_ts = price, ts
            ev = self._ladder.on_price(ts, price)
            if ev is not None:
                self._emit(ev)
                if not self._ladder.is_open():
                    self._sid = None
            return ev

    def flatten(self, ts: datetime, note: str = "session end") -> LadderEvent | None:
        """Flatten at the last tick seen for the leg; REFUSED if there was none."""
        with self._lock:
            if not self._ladder.is_open():
                return None
            price, seen_at = self._last_price, self._last_price_ts
            if price is None or seen_at is None:
                ev = self._refused_open(ts, f"{note}: no tick ever seen for the leg -- unpriced")
            else:
                closed = self._ladder.flatten(ts, price, f"{note}; last tick {seen_at:%H:%M:%S}")
                assert closed is not None
                ev = closed
                self._sid = None
            self._emit(ev)
            return ev

    # -- helpers ---------------------------------------------------------

    def _open(self, snap: Snapshot, decision: Decision) -> LadderEvent | None:
        r = decision.reasoning
        side = str(r.get("side") or "")
        refused = r.get("trade_leg_refused")
        if refused is not None:
            return self._refusal(snap.ts, side, None, f"trade leg refused: {refused}")
        leg = r.get("trade_leg")
        if not isinstance(leg, Mapping):
            return self._refusal(snap.ts, side, None, "ENTER card named no trade leg")
        side = str(leg.get("side") or side)
        strike, entry, sid = leg.get("strike"), leg.get("entry"), leg.get("security_id")
        if strike is None:
            return None
        if entry is None:
            return self._refusal(snap.ts, side, float(strike), "ENTER card carried no entry price")
        if not sid:
            return self._refusal(snap.ts, side, float(strike), "no security id for the leg")
        if self._feed_down is not None:
            return self._refusal(
                snap.ts, side, float(strike), f"tick feed down ({self._feed_down})"
            )
        if self._subscribed is None or str(sid) not in self._subscribed:
            return self._refusal(
                snap.ts, side, float(strike), f"leg {sid} not in the tick feed subscription"
            )
        self._sid = str(sid)
        self._last_price, self._last_price_ts = None, None
        return self._ladder.open(snap.ts, side, float(strike), float(entry))

    def _emit(self, ev: LadderEvent) -> None:
        self._writer.write(ev)
        self.events.append(ev)
        if self._on_event is not None:
            self._on_event(ev)

    def _refusal(self, ts: datetime, side: str, strike: float | None, note: str) -> LadderEvent:
        return LadderEvent(
            ts=ts,
            event="REFUSED",
            side=side,
            strike=strike,
            price=None,
            lots=0,
            total_lots=0,
            avg_entry=None,
            target=None,
            stop=None,
            adds_used=0,
            note=note,
        )

    def _refused_open(self, ts: datetime, note: str) -> LadderEvent:
        lad = self._ladder
        return LadderEvent(
            ts=ts,
            event="REFUSED",
            side=lad.side,
            strike=lad.strike,
            price=None,
            lots=lad.total_lots,
            total_lots=lad.total_lots,
            avg_entry=lad.avg_entry,
            target=lad.target,
            stop=lad.stop,
            adds_used=lad.adds_used,
            note=note,
        )

    def _info(self, ts: datetime, event: str, note: str) -> LadderEvent:
        lad = self._ladder
        return LadderEvent(
            ts=ts,
            event=event,
            side=lad.side,
            strike=lad.strike if lad.is_open() else None,
            price=None,
            lots=0,
            total_lots=lad.total_lots,
            avg_entry=lad.avg_entry,
            target=lad.target,
            stop=lad.stop,
            adds_used=lad.adds_used,
            note=note,
        )


# -- the pump: feed queue -> book --------------------------------------------


class FeedQueue(Protocol):
    """The slice of `FeedProcess` the pump reads. A fake is a list."""

    def poll(self, timeout: float = 0.1) -> Any: ...
    def drain(self, *, limit: int = 1000) -> list[Any]: ...
    def is_alive(self) -> bool: ...


@dataclass
class PumpStats:
    ticks: int = 0
    events: int = 0
    gaps: int = 0


class TickPump:
    """Drains the feed queue into the book on a background thread.

    Runs in the PARENT. It never touches the socket -- that lives alone in the
    `FeedProcess` child (WORKFLOW.md section 6: never block the feed). It waits
    at most `poll_seconds` for a message, then drains whatever is queued, so the
    held leg is re-checked at least once a second even in a quiet market.
    """

    def __init__(
        self,
        feed: FeedQueue,
        book: TickLadderBook,
        *,
        now: Callable[[], datetime],
        poll_seconds: float = 1.0,
    ) -> None:
        self._feed = feed
        self._book = book
        self._now = now
        self._poll = poll_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.stats = PumpStats()

    def start(self) -> None:
        self._thread = threading.Thread(target=self.run, name="tick-pump", daemon=True)
        self._thread.start()

    def stop(self, *, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    def run(self) -> None:
        while not self._stop.is_set():
            first = self._feed.poll(timeout=self._poll)
            batch = ([first] if first is not None else []) + self._feed.drain()
            for msg in batch:
                if not self.handle(msg):
                    return
            if not batch and not self._feed.is_alive():
                self._book.on_feed_down(self._now(), "feed process exited")
                return

    def handle(self, msg: Any) -> bool:
        """Apply one `FeedMessage`. False once the feed has ended for good."""
        kind = getattr(msg, "kind", None)
        if kind == "tick":
            tick = msg.tick
            if tick is None or tick.ltp is None:
                return True
            self.stats.ticks += 1
            ts = tick.last_trade_time or self._now()
            # The feed packs LTP as float32: Rs45.60 arrives as 45.5999984..., which
            # would never touch a Rs45.60 target. Premiums tick in Rs0.05, so
            # rounding to paise recovers the exchange price exactly.
            price = round(float(tick.ltp), 2)
            if self._book.on_tick(str(tick.security_id), ts, price) is not None:
                self.stats.events += 1
            return True
        if kind == "gap":
            p = msg.payload or {}
            self.stats.gaps += 1
            raw = p.get("seconds")
            seconds = None if raw is None else float(raw)
            self._book.on_gap(self._now(), seconds, str(p.get("reason", "")))
            return True
        if kind in ("error", "stopped"):
            p = msg.payload or {}
            self._book.on_feed_down(self._now(), str(p.get("reason") or kind))
            return False
        return True
