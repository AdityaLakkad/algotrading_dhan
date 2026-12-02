"""The hold book (F-126): bid/ask fills, no averaging, stop on the bid, time exit, EOD, restore."""

from __future__ import annotations

import csv
import sys
from datetime import datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from monitor.config import Settings
from monitor.dhan import IST
from monitor.executor import Executor
from monitor.hold import HoldBook, HoldConfig, charges
from monitor.hub import card_to_wire, chain_slice
from monitor.models import Leg
from monitor.scoring import Dim, SideResult

T0 = datetime(2026, 11, 12, 10, 0, 0, tzinfo=IST)
SID = "c25000"
CFG = HoldConfig(lots=10, lot_size=65, stop_pts=8.0, hold_minutes=60.0)
QTY = 650


class Clock:
    def __init__(self) -> None:
        self.t = T0

    def __call__(self) -> datetime:
        return self.t


def _side(side: str, adj: int, leg: Leg) -> SideResult:
    return SideResult(side=side, leg=leg, dims={"d1": Dim(adj, "n", None)}, iv_chg=0.0, vol_velocity=0.0,
                      move_pct=0.0, dirmove=0.0, broke_high=False, broke_low=False, at1=False,
                      raw=adj, discount=0, discount_notes=[])


def card(verdict: str = "ENTER", chosen: str = "CE") -> dict[str, Any]:
    leg = Leg(ltp=100.0, security_id=SID)
    return {"ts": T0.isoformat(), "verdict": verdict, "chosen": chosen, "atm": 25000.0, "decision": "TAKE",
            "tier": "T1", "sides": {"CE": _side("CE", 22, leg), "PE": _side("PE", 3, leg)}, "spread": 19}


def chain(ask: float = 100.5, bid: float = 99.5, missing: tuple[str, ...] = ()) -> dict[float, dict[str, Leg]]:
    return {k: {"CE": Leg(ltp=100.0, bid=bid, ask=ask, security_id=f"c{int(k)}", missing=missing),
                "PE": Leg(ltp=90.0, bid=89.5, ask=90.5, security_id=f"p{int(k)}")}
            for k in (24900.0, 24950.0, 25000.0, 25050.0, 25100.0)}


def book(tmp: Path, clk: Clock | None = None, cfg: HoldConfig = CFG) -> HoldBook:
    b = HoldBook(cfg, tmp, T0.date(), now=clk or Clock())
    b.on_feed(True)
    return b


def at(sec: float) -> datetime:
    return T0 + timedelta(seconds=sec)


def rows(p: Path) -> list[dict[str, str]]:
    with p.open(newline="") as fh:
        return list(csv.DictReader(fh))


def test_enter_buys_at_the_ask_of_the_ladders_leg(tmp_path: Path) -> None:
    b = book(tmp_path)
    assert b.on_scan(T0, card(), chain(), 50.0) == "ENTRY"
    pos = b.snapshot()["position"]
    assert pos["entry_ask"] == 100.5 and pos["stop"] == 92.5 and pos["security_id"] == SID
    assert pos["deadline"].startswith("2026-11-12T11:00:00")
    assert b.held_sids() == [SID]


def test_no_ask_is_refused_never_priced_at_ltp(tmp_path: Path) -> None:
    b = book(tmp_path)
    assert b.on_scan(T0, card(), chain(missing=("ask",)), 50.0).startswith("REFUSED: trade leg has no ask")
    assert b.on_scan(T0, card(), chain(ask=0.0), 50.0).startswith("REFUSED")
    assert b.snapshot()["position"] is None


def test_non_enter_scans_and_scans_while_open_do_not_open(tmp_path: Path) -> None:
    b = book(tmp_path)
    assert b.on_scan(T0, card("SKIP"), chain(), 50.0) == "no entry"
    b.on_scan(T0, card(), chain(), 50.0)
    assert b.on_scan(at(300), card(), chain(), 50.0) == "ENTER ignored -- position open"


def test_no_entry_after_last_entry(tmp_path: Path) -> None:
    late = T0.replace(hour=15, minute=20)
    assert book(tmp_path).on_scan(late, card(), chain(), 50.0) == "ENTER ignored -- no new entries after 15:15"


def test_feed_down_refuses_the_entry(tmp_path: Path) -> None:
    b = book(tmp_path)
    b.on_feed(False)
    assert b.on_scan(T0, card(), chain(), 50.0).startswith("REFUSED: tick feed down")


def test_stop_sells_at_the_bid_that_crossed_including_a_gap(tmp_path: Path) -> None:
    b = book(tmp_path)
    b.on_scan(T0, card(), chain(), 50.0)
    assert b.on_tick(SID, at(5), 95.0, bid=94.0, ask=95.0) is None
    ev = b.on_tick(SID, at(6), 91.0, bid=90.0, ask=91.0)  # gapped through 92.5
    assert ev is not None and ev.event == "STOP" and ev.price == 90.0
    assert ev.pnl_rupees == pytest.approx((90.0 - 100.5) * QTY)
    assert ev.net_rupees == pytest.approx(ev.pnl_rupees - charges(100.5, 90.0, QTY))
    assert b.snapshot()["position"] is None and b.held_sids() == []


def test_a_tick_without_a_bid_never_triggers_an_exit(tmp_path: Path) -> None:
    b = book(tmp_path)
    b.on_scan(T0, card(), chain(), 50.0)
    assert b.on_tick(SID, at(5), 80.0) is None  # LTP far below the stop, but no bid to sell at
    assert b.snapshot()["position"]["ltp"] == 80.0


def test_time_exit_at_the_first_bid_after_the_deadline(tmp_path: Path) -> None:
    b = book(tmp_path)
    b.on_scan(T0, card(), chain(), 50.0)
    assert b.on_tick(SID, at(3599), 110.0, bid=109.5, ask=110.5) is None
    ev = b.on_tick(SID, at(3601), 112.0, bid=111.5, ask=112.5)
    assert ev is not None and ev.event == "TIME" and ev.price == 111.5
    assert ev.pnl_rupees == pytest.approx((111.5 - 100.5) * QTY)
    assert ev.pnl_ltp_rupees == pytest.approx((112.0 - 100.0) * QTY)  # what an LTP fill would have shown


def test_ticks_for_other_legs_are_ignored(tmp_path: Path) -> None:
    b = book(tmp_path)
    b.on_scan(T0, card(), chain(), 50.0)
    assert b.on_tick("p25000", at(5), 1.0, bid=1.0, ask=1.1) is None
    assert b.snapshot()["position"] is not None


def test_eod_sells_at_the_last_bid(tmp_path: Path) -> None:
    b = book(tmp_path)
    b.on_scan(T0, card(), chain(), 50.0)
    b.on_tick(SID, at(10), 103.0, bid=102.5, ask=103.5)
    ev = b.eod()
    assert ev is not None and ev.event == "EOD" and ev.price == 102.5
    assert b.flattened and b.on_scan(at(20), card(), chain(), 50.0) == "ENTER ignored -- EOD flat done"


def test_eod_with_no_bid_is_refused_unpriced(tmp_path: Path) -> None:
    b = book(tmp_path)
    b.on_scan(T0, card(), chain(bid=0.0), 50.0)  # entry had an ask but no bid
    ev = b.eod()
    assert ev is not None and ev.event == "REFUSED" and ev.pnl_rupees is None


def test_trades_file_carries_bid_ask_ltp_and_net(tmp_path: Path) -> None:
    b = book(tmp_path)
    b.on_scan(T0, card(), chain(), 50.0)
    b.on_tick(SID, at(3601), 104.0, bid=103.5, ask=104.5)
    b.close()
    (t,) = rows(b.paths["trades"])
    assert t["exit_event"] == "TIME" and float(t["entry_ask"]) == 100.5 and float(t["exit_bid"]) == 103.5
    assert t["adj"] == "22" and float(t["net_rupees"]) == pytest.approx(float(t["pnl_rupees"]) - float(t["charges_rupees"]))
    assert b.paths["trades"].parent.name == "hold"


def test_an_open_position_survives_a_restart(tmp_path: Path) -> None:
    clk = Clock()
    b = book(tmp_path, clk)
    b.on_scan(T0, card(), chain(), 50.0)
    b.close()
    again = book(tmp_path, clk)
    pos = again.snapshot()["position"]
    assert pos is not None and pos["entry_ask"] == 100.5 and pos["stop"] == 92.5 and pos["security_id"] == SID
    ev = again.on_tick(SID, at(3601), 101.0, bid=100.0, ask=101.0)
    assert ev is not None and ev.event == "TIME"


def test_charges_are_positive_and_include_stt_on_the_sale() -> None:
    c = charges(100.0, 110.0, QTY)
    assert c > 40 + 0.001 * 110.0 * QTY


def test_executor_hold_kind_passes_bid_and_ask(tmp_path: Path) -> None:
    clk = Clock()
    ex = Executor("hold", Settings(paper_log_dir=tmp_path, hub_port=0), now=clk)
    assert isinstance(ex.book, HoldBook) and ex.book.cfg.last_entry == dtime(15, 15)
    ex.handle({"type": "hb", "feed": True})
    ex.handle({"type": "scan", "slot": T0.isoformat(), "card": card_to_wire(card()),
               "chain": chain_slice(chain(), 25000.0, 50.0), "step": 50.0})
    assert ex.held() == [SID]
    ex.handle({"type": "tick", "sid": SID, "ts": at(5).isoformat(), "ltp": 91.0, "bid": 90.0, "ask": 91.0})
    assert ex.held() == [] and ex.book.events[-1]["event"] == "STOP"


def test_the_engine_forwards_bid_and_ask_on_fno_ticks_only_when_present() -> None:
    import threading
    from collections import deque
    from types import SimpleNamespace

    from monitor.dhan import SEG_FNO, Tick
    from monitor.engine import Engine

    sent: list[dict[str, Any]] = []
    eng = Engine.__new__(Engine)
    eng._sid = {SID: (25000.0, "CE")}
    eng._legs, eng.paper = {}, None
    eng.hub = SimpleNamespace(publish=lambda msg, role=None: sent.append(msg))
    eng._lock, eng._tick_times, eng._tape = threading.Lock(), deque(), deque()
    eng.status, eng.feed = {}, SimpleNamespace(connected=True)
    eng._on_tick(Tick(SID, SEG_FNO, 8, {"ltp": 101.0, "bid": 100.5, "ask": 101.5}))
    eng._on_tick(Tick(SID, SEG_FNO, 2, {"ltp": 101.0}))  # ticker packet: no depth
    eng._on_tick(Tick(SID, SEG_FNO, 8, {"ltp": 101.0, "bid": 0.0, "ask": 101.5}))  # zero bid is absent
    assert (sent[0]["bid"], sent[0]["ask"]) == (100.5, 101.5)
    assert "bid" not in sent[1] and "ask" not in sent[1]
    assert "bid" not in sent[2] and sent[2]["ask"] == 101.5


def test_remote_hold_book_keeps_trades_as_dicts_for_the_ui(tmp_path: Path) -> None:
    """Split mode: the UI's hold page reads trades with t.get(k); the ladder's stay attribute objects."""
    from monitor.paper import PaperConfig
    from monitor.remote import RemoteBook

    b = book(tmp_path)
    b.on_scan(T0, card(), chain(), 50.0)
    b.on_tick(SID, at(3601), 104.0, bid=103.5, ask=104.5)
    wire = b.snapshot()
    b.close()
    trades = RemoteBook(CFG, wire, T0).snapshot()["trades"]
    assert len(trades) == 1 and isinstance(trades[0], dict)
    assert sum(float(t["net_rupees"]) for t in trades if t.get("net_rupees") not in (None, "")) != 0.0
    ladder = RemoteBook(object.__new__(PaperConfig), {"trades": [{"exit_ts": "x", "pnl_rupees": 1.0}]}, T0).snapshot()
    assert ladder["trades"][0].pnl_rupees == 1.0


def test_no_sit_out_label_regime_c_shows_as_skip() -> None:
    """Operator 2026-11-13: only TAKE / LOG-ONLY / WATCH / SKIP are shown."""
    from monitor.remote import _relabel
    from monitor.scoring import human_decision

    assert human_decision("SKIP", False, True) == "SKIP"
    assert human_decision("ENTER", True, False) == "TAKE" and human_decision("WATCH", False, False) == "WATCH"
    assert _relabel({"decision": "SIT-OUT"})["decision"] == "SKIP"
    assert _relabel({"from": "SIT-OUT PE", "to": "WATCH CE"}) == {"from": "SKIP PE", "to": "WATCH CE"}
