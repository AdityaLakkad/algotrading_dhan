"""The UI's view of the data service in split mode (F-122).

`RemoteEngine` mirrors the hub's `init` / `row` / `market` messages into the
same attributes the pages read from `engine.Engine` (latest, status, series(),
tape(), baseline, ...), plus each executor's book as a `RemoteBook`. It runs a
hub client on its own thread; the UI never blocks on it and never writes to it.
"""

from __future__ import annotations

import asyncio
import threading
from collections import deque
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any

from .config import Settings, load_params
from .engine import now_ist
from .executor import hold_config, ladder_config
from .hold import HoldConfig
from .hub import HubClient, card_from_wire
from .models import DayBaseline
from .paper import PaperConfig


def _relabel(d: dict[str, Any]) -> dict[str, Any]:
    """SIT-OUT -> SKIP for rows/transitions from a data service started before 2026-11-13."""
    for k in ("decision", "to", "from"):
        v = d.get(k)
        if isinstance(v, str) and v.startswith("SIT-OUT"):
            d[k] = "SKIP" + v[len("SIT-OUT"):]
    return d


class RemoteBook:
    """An executor's last published snapshot, in the shape its local book returns.

    The ladder (paper.PaperEngine) returns trades as objects, so they come back as
    attribute objects; the hold book (hold.HoldBook) returns plain dicts, so they stay dicts.
    """

    def __init__(self, cfg: PaperConfig | HoldConfig, snap: dict[str, Any], received: datetime) -> None:
        self.cfg = cfg
        self._snap = snap
        self.received = received

    def snapshot(self) -> dict[str, Any]:
        snap = dict(self._snap)
        trades = list(snap.get("trades") or [])
        snap["trades"] = trades if isinstance(self.cfg, HoldConfig) else [SimpleNamespace(**t) for t in trades]
        return snap


class RemoteEngine:
    def __init__(self, settings: Settings | None = None) -> None:
        self.s = settings or Settings.from_env()
        self.cfg = load_params(self.s)
        self._book_cfg: dict[str, PaperConfig | HoldConfig] = {
            "ladder": ladder_config(self.s, self.cfg), "hold": hold_config(self.s, self.cfg)}
        self.client = HubClient("ui", "streamlit", port=self.s.hub_port)
        self._lock = threading.Lock()
        self._series: deque[dict[str, Any]] = deque(maxlen=8000)
        self.transitions: deque[dict[str, Any]] = deque(maxlen=500)
        self._tape: list[dict[str, Any]] = []
        self._tps = 0.0
        self._books: dict[str, tuple[dict[str, Any], datetime]] = {}
        self.latest: dict[str, Any] | None = None
        self.latest_card: dict[str, Any] | None = None
        self.status: dict[str, Any] = {"errors": {}}
        self.baseline: DayBaseline | None = None
        self.expiry: date | None = None
        self.day: date = now_ist().date()
        self.next_paper_scan: datetime | None = None
        self.last_market_at: datetime | None = None
        self._thread = threading.Thread(target=lambda: asyncio.run(self._run()), name="hub-mirror", daemon=True)
        self._thread.start()

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()

    @property
    def hub_connected(self) -> bool:
        return self.client.connected

    def series(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._series)

    def tape(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._tape)

    def ticks_per_sec(self, window: float = 5.0) -> float:
        return self._tps

    def book(self, name: str) -> RemoteBook | None:
        with self._lock:
            got = self._books.get(name)
        return None if got is None else RemoteBook(self._book_cfg[name], got[0], got[1])

    @property
    def paper(self) -> RemoteBook | None:
        return self.book("ladder")

    @property
    def hold(self) -> RemoteBook | None:
        return self.book("hold")

    def executor_connected(self, name: str) -> bool:
        """Is that executor connected to the hub right now (the data service's view)?"""
        return any(c.get("role") == "executor" and c.get("name") == name
                   for c in self.status.get("hub_clients") or [])

    # -- mirror ------------------------------------------------------------

    async def _run(self) -> None:
        async for msg in self.client.messages():
            self.apply(msg)

    def apply(self, msg: dict[str, Any]) -> None:
        kind = msg.get("type")
        now = now_ist()
        with self._lock:
            if kind == "init":
                self._series.clear()
                self._series.extend(_relabel(r) for r in msg.get("series") or [])
                self.transitions.clear()
                self.transitions.extend(_relabel(t) for t in msg.get("transitions") or [])
                self.latest = self._series[-1] if self._series else None
                self._set_books(msg.get("books") or {}, now)
            elif kind == "row":
                self._series.append(_relabel(msg["row"]))
                self.latest = msg["row"]
                if msg.get("transition"):
                    self.transitions.appendleft(_relabel(msg["transition"]))
            elif kind == "market":
                self.status = msg.get("status") or {"errors": {}}
                self._tape = msg.get("tape") or []
                if msg.get("ticks_per_sec") is not None:  # absent: keep the last reading
                    self._tps = float(msg["ticks_per_sec"])
                self.day = date.fromisoformat(msg["day"]) if msg.get("day") else self.day
                self.expiry = date.fromisoformat(msg["expiry"]) if msg.get("expiry") else None
                self.baseline = DayBaseline.from_json(msg["baseline"]) if msg.get("baseline") else None
                self.latest_card = card_from_wire(msg["card"]) if msg.get("card") else None
                self.next_paper_scan = datetime.fromisoformat(msg["next_scan"]) if msg.get("next_scan") else None
                self._set_books(msg.get("books") or {}, now)
                self.last_market_at = now
            elif kind == "down":
                self.status = {**self.status, "feed_connected": False,
                               "errors": {**(self.status.get("errors") or {}),
                                          "hub": f"data service unreachable: {self.client.last_error}"}}

    def _set_books(self, books: dict[str, Any], now: datetime) -> None:
        for name, snap in books.items():
            if name not in self._book_cfg or not snap:
                continue
            prev = self._books.get(name)
            if prev is None or prev[0] != snap:
                self._books[name] = (snap, now)
