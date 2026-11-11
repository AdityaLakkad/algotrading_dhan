"""Split mode (F-122): the wire format and a real localhost hub -> executor run."""

from __future__ import annotations

import asyncio
import socket
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import websockets

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from monitor import hub as hubmod
from monitor.config import Settings
from monitor.dhan import IST
from monitor.executor import HB_TIMEOUT_S, Executor
from monitor.hub import Hub, HubClient, card_from_wire, card_to_wire, chain_from_wire, chain_slice
from monitor.models import Leg
from monitor.paper import PaperBook
from monitor.scoring import Dim, SideResult

T0 = datetime(2026, 10, 19, 9, 30, 0, tzinfo=IST)


def _side(side: str, adj: int) -> SideResult:
    return SideResult(side=side, leg=Leg(ltp=100.0, security_id="111", missing=("iv",)),
                      dims={"d1": Dim(adj, "n", None), "d2": Dim(0, "", "veto")}, iv_chg=1.5,
                      vol_velocity=2.0, move_pct=0.1, dirmove=0.2, broke_high=False, broke_low=True, at1=False,
                      raw=adj, discount=-1, discount_notes=["x"])


def card(verdict: str = "ENTER") -> dict[str, Any]:
    return {"ts": T0.isoformat(), "verdict": verdict, "chosen": "CE", "atm": 25000.0, "decision": "TAKE",
            "tier": "A", "sides": {"CE": _side("CE", 20), "PE": _side("PE", 1)}, "spread": 19,
            "spot": 25010.0, "reasons": ["r"], "at": {"AT1": False}, "targets": {"t1": 1.0}, "index": "NIFTY"}


def chain() -> dict[float, dict[str, Leg]]:
    return {k: {"CE": Leg(ltp=100.0 + (25000 - k) / 10, security_id=f"c{int(k)}"),
                "PE": Leg(ltp=90.0, security_id=f"p{int(k)}")}
            for k in (24850.0, 24900.0, 24950.0, 25000.0, 25050.0, 25100.0, 25150.0)}


def test_card_round_trips_with_real_side_objects() -> None:
    back = card_from_wire(card_to_wire(card()))
    ce = back["sides"]["CE"]
    assert isinstance(ce, SideResult) and ce.adj == 19 and ce.vetoes == ["veto"] and ce.scores == {"d1": 20, "d2": 0}
    assert ce.leg.missing == ("iv",) and ce.leg.security_id == "111"
    assert back["verdict"] == "ENTER" and back["at"] == {"AT1": False}


def test_chain_slice_keeps_two_strikes_each_side() -> None:
    sl = chain_from_wire(chain_slice(chain(), 25000.0, 50.0))
    assert sorted(sl) == [24900.0, 24950.0, 25000.0, 25050.0, 25100.0]
    assert sl[25000.0]["CE"] == chain()[25000.0]["CE"]


def test_chain_slice_without_atm_is_empty() -> None:
    assert chain_slice(chain(), None, 50.0) == {}


# -- executor message handling (no socket) ---------------------------------------


class Clock:
    def __init__(self) -> None:
        self.t = T0

    def __call__(self) -> datetime:
        return self.t


def settings(tmp: Path, port: int = 0) -> Settings:
    return Settings(paper_log_dir=tmp, hub_port=port)


def scan_msg(verdict: str = "ENTER", slot: datetime = T0) -> dict[str, Any]:
    return {"type": "scan", "slot": slot.isoformat(), "card": card_to_wire(card(verdict)),
            "chain": chain_slice(chain(), 25000.0, 50.0), "step": 50.0, "timing": {"duration_ms": 1}}


def tick(ltp: float, sec: float, sid: str = "c25000") -> dict[str, Any]:
    return {"type": "tick", "sid": sid, "ts": (T0 + timedelta(seconds=sec)).isoformat(), "ltp": ltp}


def test_the_ladder_executor_builds_the_ladder_book(tmp_path: Path) -> None:
    ex = Executor("ladder", settings(tmp_path), now=Clock())
    assert isinstance(ex.book, PaperBook)


def test_unknown_executor_kind_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        Executor("martingale", settings(tmp_path))
    with pytest.raises(ValueError):  # the pure-trailing book (F-122) was removed
        Executor("trail", settings(tmp_path))


def test_the_ladder_opens_on_the_scan_and_exits_at_target(tmp_path: Path) -> None:
    lad = Executor("ladder", settings(tmp_path), now=Clock())
    lad.handle({"type": "hb", "feed": True})
    lad.handle(scan_msg())
    assert lad.held() == ["c25000"]
    lad.handle(tick(103.5, 1))
    assert lad.book.events[-1]["event"] == "TARGET"
    assert lad.held() == []
    assert lad.book.paths["signals"].exists() and lad.book.paths["both_sides"].exists()


def test_hub_down_or_silent_means_feed_down(tmp_path: Path) -> None:
    clk = Clock()
    ex = Executor("ladder", settings(tmp_path), now=clk)
    ex.handle({"type": "hb", "feed": True})
    ex.handle(scan_msg())
    clk.t = T0 + timedelta(seconds=HB_TIMEOUT_S + 1)
    ex.tick_clock()
    assert ex.feed_up is False and ex.book.events[-1]["event"] == "GAP"
    ex.handle({"type": "hb", "feed": True})
    ex.handle({"type": "down"})
    assert ex.feed_up is False


def test_executor_flattens_at_eod(tmp_path: Path) -> None:
    clk = Clock()
    ex = Executor("ladder", settings(tmp_path), now=clk)
    ex.handle({"type": "hb", "feed": True})
    ex.handle(scan_msg())
    ex.handle(tick(101.0, 5))
    clk.t = T0.replace(hour=15, minute=25)
    ex.last_hb = clk.t
    ex.tick_clock()
    assert ex.book.events[-1]["event"] == "EOD" and not ex.held()


# -- a real socket: hub -> the executor --------------------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_end_to_end_over_localhost(tmp_path: Path) -> None:
    async def run() -> tuple[Executor, Hub]:
        port = _free_port()
        hub = Hub(port=port)
        server = asyncio.create_task(hub.serve())
        clk = Clock()
        exs = [Executor(k, settings(tmp_path, port), client=HubClient("executor", k, port=port), now=clk)
               for k in ("ladder",)]
        consumers = [asyncio.create_task(ex._consume()) for ex in exs]
        for _ in range(100):  # wait for the hello
            if sum(c["role"] == "executor" for c in hub.clients()) == 1:
                break
            await asyncio.sleep(0.02)
        hub.publish({"type": "hb", "feed": True})
        hub.publish(scan_msg(), role="executor")
        for i, p in enumerate([103.5, 106.5, 105.5]):
            hub.publish(tick(p, i + 1), role="executor")
        hub.publish({"type": "row", "row": {}}, role="ui")  # not for executors
        for _ in range(100):
            if all(not ex.held() and ex.book.events for ex in exs):
                break
            await asyncio.sleep(0.02)
        for t in (*consumers, server):
            t.cancel()
        return exs[0], hub

    lad, _hub = asyncio.run(run())
    assert lad.book.events[-1]["event"] == "TARGET"


async def _bound(port: int) -> None:
    for _ in range(100):
        try:
            _r, w = await asyncio.open_connection("127.0.0.1", port)
            w.close()
            return
        except OSError:
            await asyncio.sleep(0.02)


def test_slow_client_is_cut_loose_not_waited_on() -> None:
    async def run() -> tuple[bool, float]:
        port = _free_port()
        hub = Hub(port=port)
        server = asyncio.create_task(hub.serve())
        await _bound(port)
        async with websockets.connect(f"ws://127.0.0.1:{port}", close_timeout=0.1) as ws:
            await ws.send(hubmod.dumps({"type": "hello", "role": "executor", "name": "slow"}))
            for _ in range(50):
                if hub.clients() and hub.clients()[0]["role"] == "executor":
                    break
                await asyncio.sleep(0.02)
            (c,) = hub._clients
            c.q = asyncio.Queue(maxsize=3)  # the sender is parked on the old queue: nothing drains this one
            t0 = asyncio.get_running_loop().time()
            for i in range(50):
                hub.publish(tick(100.0, i), role="executor")  # must never block
            elapsed = asyncio.get_running_loop().time() - t0
        server.cancel()
        return c.dropped, elapsed

    dropped, elapsed = asyncio.run(run())
    assert dropped and elapsed < 0.5
