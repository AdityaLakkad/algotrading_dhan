"""The local fan-out between the monitor's processes (F-122, split mode).

    data service  --(ws://127.0.0.1:MONITOR_HUB_PORT)-->  executor: ladder
                                                       -->  Streamlit UI

One JSON object per WebSocket message. The data service owns the Dhan feed,
the chain, the candles and the 5m scan; it never holds a position. Each
executor holds one book and never talks to Dhan. Bound to 127.0.0.1 only.

Messages, data service -> clients:

    hb      every second: feed state, next scan, server time   (all)
    scan    one per grid slot: card, chain slice, step, timing (executors)
    tick    every F&O LTP tick: sid, ts, ltp                   (executors)
    init    on connect: series, transitions, book snapshots    (ui)
    row     every evaluation row                               (ui)
    market  every second: status, tape, card, baseline, books  (ui)

clients -> data service:

    hello   {"role": "executor"|"ui", "name": ...}
    hold    {"sids": [...]} -- legs an executor holds; kept subscribed
    book    {"name", "snapshot"} -- an executor's book, relayed to the UI

A slow client is DISCONNECTED (bounded queue), never allowed to back-pressure
the engine loop; an executor that loses the hub treats it as a feed loss.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
from typing import Any

import websockets

from .models import Leg
from .scoring import Dim, SideResult

DEFAULT_PORT = 8765
QUEUE_MAX = 20000


# ---------------------------------------------------------------------------
# Wire format
# ---------------------------------------------------------------------------


def _default(o: Any) -> Any:
    if isinstance(o, datetime | date):
        return o.isoformat()
    if is_dataclass(o) and not isinstance(o, type):
        return asdict(o)
    if isinstance(o, set | tuple):
        return list(o)
    return str(o)


def dumps(msg: dict[str, Any]) -> str:
    return json.dumps(msg, default=_default, separators=(",", ":"))


def side_to_wire(r: SideResult) -> dict[str, Any]:
    return asdict(r)


def side_from_wire(d: dict[str, Any]) -> SideResult:
    leg = dict(d["leg"])
    leg["missing"] = tuple(leg.get("missing") or ())
    return SideResult(**{**d, "leg": Leg(**leg), "dims": {k: Dim(**v) for k, v in d["dims"].items()},
                         "discount_notes": list(d.get("discount_notes") or [])})


def card_to_wire(card: dict[str, Any]) -> dict[str, Any]:
    out = dict(card)
    out["sides"] = {k: side_to_wire(v) for k, v in (card.get("sides") or {}).items()}
    return json.loads(dumps(out))


def card_from_wire(d: dict[str, Any]) -> dict[str, Any]:
    out = dict(d)
    out["sides"] = {k: side_from_wire(v) for k, v in (d.get("sides") or {}).items()}
    return out


def chain_slice(chain: dict[float, dict[str, Leg]], atm: float | None, step: float, width: int = 2) -> dict[str, Any]:
    """The legs within `width` strikes of ATM -- enough for atm / itm_1 / otm_1."""
    if atm is None:
        return {}
    return {str(k): {s: asdict(leg) for s, leg in sides.items()}
            for k, sides in chain.items() if abs(k - atm) <= width * step + 1e-6}


def chain_from_wire(d: dict[str, Any]) -> dict[float, dict[str, Leg]]:
    return {float(k): {s: Leg(**{**leg, "missing": tuple(leg.get("missing") or ())}) for s, leg in sides.items()}
            for k, sides in d.items()}


# ---------------------------------------------------------------------------
# Server (runs on the data service's engine loop)
# ---------------------------------------------------------------------------


class _Client:
    def __init__(self, ws: Any) -> None:
        self.ws = ws
        self.role = "?"
        self.name = "?"
        self.holds: set[str] = set()
        self.q: asyncio.Queue[str] = asyncio.Queue(maxsize=QUEUE_MAX)
        self.dropped = False


class Hub:
    def __init__(self, port: int = DEFAULT_PORT, host: str = "127.0.0.1") -> None:
        self.host, self.port = host, port
        self._clients: set[_Client] = set()
        self.books: dict[str, dict[str, Any]] = {}  # name -> latest snapshot (relayed to UIs)
        self.on_ui_connect: Any = None  # () -> dict, the `init` payload
        self.on_holds_changed: Any = None  # async () -> None
        self.disconnects = 0

    def held_sids(self) -> set[str]:
        return {s for c in self._clients for s in c.holds}

    def clients(self) -> list[dict[str, Any]]:
        return [{"role": c.role, "name": c.name, "queued": c.q.qsize(), "holds": sorted(c.holds)}
                for c in self._clients]

    async def serve(self) -> None:
        async with websockets.serve(self._handle, self.host, self.port, max_size=None, ping_interval=20):
            await asyncio.Future()

    def publish(self, msg: dict[str, Any], role: str | None = None) -> None:
        """Queue `msg` for every client (of `role`). Never awaits."""
        targets = [c for c in self._clients if c.role != "?" and (role is None or c.role == role)]
        if not targets:
            return
        text = dumps(msg)
        for c in targets:
            try:
                c.q.put_nowait(text)
            except asyncio.QueueFull:
                if not c.dropped:  # too slow: cut it loose rather than stall the engine
                    c.dropped = True
                    asyncio.get_running_loop().create_task(c.ws.close(code=1013, reason="client too slow"))

    async def _handle(self, ws: Any) -> None:
        c = _Client(ws)
        self._clients.add(c)
        sender = asyncio.create_task(self._send(c))
        try:
            async for raw in ws:
                msg = json.loads(raw)
                kind = msg.get("type")
                if kind == "hello":
                    c.role, c.name = str(msg.get("role")), str(msg.get("name"))
                    if c.role == "ui" and self.on_ui_connect is not None:
                        c.q.put_nowait(dumps({"type": "init", **self.on_ui_connect(), "books": self.books}))
                elif kind == "hold":
                    c.holds = {str(s) for s in msg.get("sids") or []}
                    if self.on_holds_changed is not None:
                        await self.on_holds_changed()
                elif kind == "book":
                    self.books[str(msg.get("name"))] = msg.get("snapshot") or {}
        except websockets.ConnectionClosed:
            pass
        finally:
            self._clients.discard(c)
            self.disconnects += 1
            sender.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sender

    @staticmethod
    async def _send(c: _Client) -> None:
        with contextlib.suppress(websockets.ConnectionClosed):
            while True:
                await c.ws.send(await c.q.get())


# ---------------------------------------------------------------------------
# Client (executors and the UI mirror)
# ---------------------------------------------------------------------------


class HubClient:
    """Reconnecting client. `messages()` yields decoded messages forever, and a
    synthetic {"type": "down"} each time the connection is lost."""

    def __init__(self, role: str, name: str, port: int = DEFAULT_PORT, host: str = "127.0.0.1") -> None:
        self.url = f"ws://{host}:{port}"
        self.role, self.name = role, name
        self.connected = False
        self.reconnects = 0
        self.last_error: str | None = None
        self._ws: Any = None
        self._holds: list[str] = []

    async def send(self, msg: dict[str, Any]) -> None:
        ws = self._ws
        if ws is None:
            return
        with contextlib.suppress(websockets.ConnectionClosed):
            await ws.send(dumps(msg))

    async def hold(self, sids: list[str]) -> None:
        self._holds = sorted(sids)
        await self.send({"type": "hold", "sids": self._holds})

    async def messages(self) -> AsyncIterator[dict[str, Any]]:
        backoff = 0.5
        while True:
            try:
                async with websockets.connect(self.url, max_size=None, open_timeout=5, ping_interval=20) as ws:
                    self._ws, self.connected, backoff = ws, True, 0.5
                    await ws.send(dumps({"type": "hello", "role": self.role, "name": self.name}))
                    if self._holds:
                        await ws.send(dumps({"type": "hold", "sids": self._holds}))
                    async for raw in ws:
                        yield json.loads(raw)
            except (OSError, websockets.WebSocketException, TimeoutError) as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"[:200]
            if self.connected:
                self.reconnects += 1
            self._ws, self.connected = None, False
            yield {"type": "down"}
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 5.0)
