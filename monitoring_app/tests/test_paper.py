from __future__ import annotations

import csv
import sys
from datetime import datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from monitor.dhan import IST
from monitor.models import Leg
from monitor.paper import (
    BOTH_SIDES_COLUMNS,
    LADDER_COLUMNS,
    SIGNAL_COLUMNS,
    Ladder,
    PaperBook,
    PaperConfig,
    next_scan,
    scan_times,
    trade_strike,
    trades_from_events,
)
from monitor.scoring import Dim, SideResult

CFG = PaperConfig(lots=10, lot_size=65, target_pts=3.0, stop_pts=10.0, max_adds=3, strike_selection="otm_1")
ATM_CFG = PaperConfig(lots=10, lot_size=65, target_pts=3.0, stop_pts=10.0, max_adds=3)
DEFAULT = PaperConfig(lots=10, lot_size=65)
T0 = datetime(2026, 10, 5, 9, 30, 0, tzinfo=IST)


def at(sec: int) -> datetime:
    return T0 + timedelta(seconds=sec)


# -- schedule ---------------------------------------------------------------


def test_grid_is_0930_to_1525_every_5_min() -> None:
    ts = scan_times(CFG)
    assert ts[0] == dtime(9, 30) and ts[-1] == dtime(15, 25) and len(ts) == 72


def test_next_scan_is_strictly_after_now_and_none_after_the_last() -> None:
    assert next_scan(datetime(2026, 10, 5, 9, 16, tzinfo=IST), CFG) == T0
    assert next_scan(T0, CFG) == T0 + timedelta(minutes=5)
    assert next_scan(datetime(2026, 10, 5, 10, 2, 7, tzinfo=IST), CFG).time() == dtime(10, 5)
    assert next_scan(datetime(2026, 10, 5, 15, 25, tzinfo=IST), CFG) is None
    assert next_scan(datetime(2026, 10, 4, 10, 0, tzinfo=IST), CFG) is None  # Sunday


def test_trade_strike_otm_itm_atm() -> None:
    assert trade_strike(25000, 50, "CE", "otm_1") == 25050
    assert trade_strike(25000, 50, "PE", "otm_1") == 24950
    assert trade_strike(25000, 50, "CE", "itm_1") == 24950
    assert trade_strike(25000, 50, "PE", "atm") == 25000
    assert trade_strike(25000, 50, "PE", "otm_7") is None


# -- the ladder -------------------------------------------------------------


def test_target_is_avg_plus_3() -> None:
    lad = Ladder(CFG)
    lad.open(T0, "CE", 25050, "111", 100.0)
    assert (lad.target, lad.stop) == (103.0, 90.0)
    assert lad.on_price(at(1), 102.95) is None
    ev = lad.on_price(at(2), 103.4)
    assert ev is not None and ev.event == "TARGET" and ev.price == 103.0
    assert ev.pnl_rupees == pytest.approx(3.0 * 10 * 65)
    assert not lad.is_open()


def test_three_averages_then_fourth_stop_closes() -> None:
    lad = Ladder(CFG)
    lad.open(T0, "PE", 24950, "222", 100.0)
    ev1 = lad.on_price(at(1), 89.0)  # stop 90 -> add @90, avg 95
    assert ev1.event == "ADD" and ev1.price == 90.0 and lad.avg_entry == 95.0 and lad.total_lots == 20
    assert (lad.target, lad.stop) == (98.0, 85.0)
    ev2 = lad.on_price(at(2), 85.0)  # add @85 -> avg 91.67
    assert ev2.event == "ADD" and lad.total_lots == 30 and lad.avg_entry == pytest.approx(91.67)
    ev3 = lad.on_price(at(3), 81.0)  # stop 81.67 -> add @81.67
    assert ev3.event == "ADD" and lad.adds_used == 3 and lad.total_lots == 40
    stop4 = lad.stop
    ev4 = lad.on_price(at(4), stop4 - 0.05)
    assert ev4.event == "STOP" and ev4.price == stop4 and "ladder exhausted" in ev4.note
    assert ev4.lots == 40 and ev4.pnl_rupees < 0 and not lad.is_open()


def test_averaging_then_target_off_the_new_average() -> None:
    lad = Ladder(CFG)
    lad.open(T0, "CE", 25050, "1", 100.0)
    lad.on_price(at(1), 90.0)  # add, avg 95, target 98
    ev = lad.on_price(at(2), 98.0)
    assert ev.event == "TARGET" and ev.pnl_rupees == pytest.approx(3.0 * 20 * 65)


def test_one_event_per_tick_and_no_lookback() -> None:
    lad = Ladder(CFG)
    lad.open(T0, "CE", 25050, "1", 100.0)
    assert lad.on_price(T0, 50.0) is None  # at the entry instant: ignored
    ev = lad.on_price(at(1), 50.0)  # far through several stops: one add only
    assert ev.event == "ADD" and lad.adds_used == 1


def test_second_open_while_open_refuses() -> None:
    lad = Ladder(CFG)
    lad.open(T0, "CE", 25050, "1", 100.0)
    with pytest.raises(RuntimeError):
        lad.open(at(1), "PE", 24950, "2", 90.0)


# -- the book ---------------------------------------------------------------


def side(name: str, adj: int, sid: str = "") -> SideResult:
    dims = {f"d{i}": Dim(score=1, note="") for i in range(1, 13)}
    r = SideResult(side=name, leg=Leg(ltp=100.0, security_id=sid), dims=dims, iv_chg=0.0,
                   vol_velocity=0.0, move_pct=0.0, dirmove=0.0, broke_high=False, broke_low=False, at1=False)
    r.raw = adj
    return r


def card(verdict: str, chosen: str = "CE", decision: str = "TAKE") -> dict[str, Any]:
    return {
        "ts": T0.isoformat(), "index": "NIFTY", "spot": 25010.0, "atm": 25000.0, "dte": 1,
        "regime": "A", "vix_chg": 1.2, "pcr": 0.9, "chosen": chosen, "tier": "T1",
        "verdict": verdict, "live": verdict == "ENTER", "lots": 1, "decision": decision,
        "reasons": ["r1"], "at": {"AT1": False, "AT2": True}, "spread": 12.0,
        "spread_rule_fired": True, "weighted_adj": 20.0, "entry_ref": 101.0,
        "sides": {"CE": side("CE", 22), "PE": side("PE", 10)},
    }


def chain(ce_ltp: float | None = 80.0, sid: str = "555") -> dict[float, dict[str, Leg]]:
    legs: dict[float, dict[str, Leg]] = {25000.0: {"CE": Leg(ltp=100.0, security_id="1")}}
    if ce_ltp is not None:
        legs[25050.0] = {"CE": Leg(ltp=ce_ltp, security_id=sid)}
    return legs


class Clock:
    def __init__(self) -> None:
        self.t = T0

    def __call__(self) -> datetime:
        return self.t


def rows(path: Path) -> list[dict[str, str]]:
    with path.open(newline="") as fh:
        return list(csv.DictReader(fh))


def test_enter_opens_otm_leg_and_writes_all_four_logs(tmp_path: Path) -> None:
    clock = Clock()
    book = PaperBook(CFG, tmp_path, T0.date(), now=clock)
    action = book.on_scan(T0, card("ENTER"), chain(), 50.0)
    assert action == "ENTRY"
    pos = book.snapshot()["position"]
    assert pos["side"] == "CE" and pos["strike"] == 25050 and pos["avg_entry"] == 80.0 and pos["total_lots"] == 10

    sig, both, lad = rows(book.paths["signals"]), rows(book.paths["both_sides"]), rows(book.paths["ladder"])
    assert list(sig[0]) == SIGNAL_COLUMNS and list(both[0]) == BOTH_SIDES_COLUMNS and list(lad[0]) == LADDER_COLUMNS
    assert sig[0]["ts_ist"] == "2026-10-05 09:30:00" and sig[0]["ce_adj"] == "22" and sig[0]["anti_traps"] == "at2"
    assert both[0]["trade_strike"] == "25050" and both[0]["trade_entry"] == "80" and both[0]["spread"] == "12"
    assert lad[0]["event"] == "ENTRY" and lad[0]["strike"] == "25050"
    assert '"event": "scan"' in book.paths["run"].read_text()

    clock.t = at(3)
    assert book.on_tick("999", at(3), 200.0) is None  # some other leg
    ev = book.on_tick("555", at(3), 83.0)
    assert ev.event == "TARGET"
    t = book.snapshot()["trades"]
    assert len(t) == 1 and t[0].status == "WIN" and t[0].pnl_rupees == pytest.approx(3 * 10 * 65)


def test_default_trades_the_atm_leg(tmp_path: Path) -> None:
    assert DEFAULT.strike_selection == "atm"
    book = PaperBook(ATM_CFG, tmp_path, T0.date(), now=Clock())
    assert book.on_scan(T0, card("ENTER"), chain(), 50.0) == "ENTRY"
    pos = book.snapshot()["position"]
    assert pos["side"] == "CE" and pos["strike"] == 25000 and pos["avg_entry"] == 100.0
    assert rows(book.paths["both_sides"])[0]["trade_strike"] == "25000"


def test_non_enter_scan_logs_but_does_not_trade(tmp_path: Path) -> None:
    book = PaperBook(CFG, tmp_path, T0.date(), now=Clock())
    assert book.on_scan(T0, card("WATCH", decision="WATCH"), chain(), 50.0) == "no entry"
    assert book.snapshot()["position"] is None
    assert len(rows(book.paths["signals"])) == 1 and rows(book.paths["ladder"]) == []


def test_enter_while_open_is_ignored(tmp_path: Path) -> None:
    book = PaperBook(CFG, tmp_path, T0.date(), now=Clock())
    book.on_scan(T0, card("ENTER"), chain(), 50.0)
    assert book.on_scan(at(300), card("ENTER"), chain(), 50.0) == "ENTER ignored -- position open"
    assert len(book.snapshot()["trades"]) == 1


def test_missing_trade_leg_is_refused_never_atm(tmp_path: Path) -> None:
    book = PaperBook(CFG, tmp_path, T0.date(), now=Clock())
    action = book.on_scan(T0, card("ENTER"), chain(ce_ltp=None), 50.0)
    assert action.startswith("REFUSED") and book.snapshot()["position"] is None
    assert rows(book.paths["ladder"])[0]["event"] == "REFUSED"


def test_leg_without_security_id_is_refused(tmp_path: Path) -> None:
    book = PaperBook(CFG, tmp_path, T0.date(), now=Clock())
    assert book.on_scan(T0, card("ENTER"), chain(sid=""), 50.0).startswith("REFUSED")


def test_eod_flattens_at_last_tick(tmp_path: Path) -> None:
    clock = Clock()
    book = PaperBook(CFG, tmp_path, T0.date(), now=clock)
    book.on_scan(T0, card("ENTER"), chain(), 50.0)
    clock.t = at(5)
    book.on_tick("555", at(5), 81.5)
    ev = book.eod()
    assert ev.event == "EOD" and ev.price == 81.5 and ev.pnl_rupees == pytest.approx(1.5 * 10 * 65)
    assert book.on_scan(at(600), card("ENTER"), chain(), 50.0) == "ENTER ignored -- EOD flat done"


def test_restart_restores_open_position_from_ladder_log(tmp_path: Path) -> None:
    clock = Clock()
    book = PaperBook(CFG, tmp_path, T0.date(), now=clock)
    book.on_scan(T0, card("ENTER"), chain(), 50.0)
    clock.t = at(10)
    book.on_tick("555", at(10), 70.0)  # add @70, avg 75
    book.close()

    clock.t = at(20)
    again = PaperBook(CFG, tmp_path, T0.date(), now=clock)
    pos = again.snapshot()["position"]
    assert pos is not None and pos["avg_entry"] == 75.0 and pos["total_lots"] == 20 and pos["adds_used"] == 1
    ev = again.on_tick("555", at(21), 78.0)
    assert ev.event == "TARGET" and ev.pnl_rupees == pytest.approx(3 * 20 * 65)


def test_feed_loss_while_open_is_logged_as_gap(tmp_path: Path) -> None:
    book = PaperBook(CFG, tmp_path, T0.date(), now=Clock())
    book.on_feed(True)
    book.on_scan(T0, card("ENTER"), chain(), 50.0)
    book.on_feed(False)
    assert rows(book.paths["ladder"])[-1]["event"] == "GAP"
    # and a new entry with the feed down is refused
    book2 = PaperBook(CFG, tmp_path / "b", T0.date(), now=Clock())
    book2.on_feed(True)
    book2.on_feed(False)
    assert book2.on_scan(T0, card("ENTER"), chain(), 50.0).startswith("REFUSED")


def test_trades_grouping_counts_averages() -> None:
    ev = [
        {"ts_ist": "2026-10-05 09:30:01", "event": "ENTRY", "side": "CE", "strike": "25050", "price": "80",
         "lots": "10", "total_lots": "10", "avg_entry": "80", "target": "83", "stop": "70"},
        {"ts_ist": "2026-10-05 09:40:00", "event": "ADD", "side": "CE", "strike": "25050", "price": "70",
         "lots": "10", "total_lots": "20", "avg_entry": "75", "target": "78", "stop": "65"},
        {"ts_ist": "2026-10-05 09:50:00", "event": "STOP", "side": "CE", "strike": "25050", "price": "65",
         "lots": "20", "total_lots": "0", "pnl_rupees": "-13000"},
    ]
    (t,) = trades_from_events(ev)
    assert t.adds == 1 and t.status == "LOSS" and t.exit_event == "STOP" and t.pnl_rupees == -13000


def test_defaults_are_operator_numbers() -> None:
    assert (DEFAULT.target_pts, DEFAULT.stop_pts, DEFAULT.max_adds) == (3.0, 8.0, 3)
    assert DEFAULT.last_entry == dtime(15, 15) and DEFAULT.eod_flat == dtime(15, 25)


def test_no_entry_after_1515_but_scan_still_logged(tmp_path: Path) -> None:
    book = PaperBook(CFG, tmp_path, T0.date(), now=Clock())
    late = T0.replace(hour=15, minute=20)
    assert book.on_scan(late, card("ENTER"), chain(), 50.0).startswith("ENTER ignored -- no new entries after 15:15")
    assert book.snapshot()["position"] is None and len(rows(book.paths["signals"])) == 1
    last_ok = T0.replace(hour=15, minute=15)
    assert book.on_scan(last_ok, card("ENTER"), chain(), 50.0) == "ENTRY"


# -- F-123: conditional averaging, entry gate, feed guards, net P&L ----------

from dataclasses import replace  # noqa: E402

from monitor.paper import TRADE_COLUMNS, net_pnl  # noqa: E402

COND = replace(ATM_CFG, stop_pts=8.0, averaging="conditional", avg_min_secs=60.0, avg_tiers=("T1",))


def test_conditional_t1_slow_first_stop_averages_then_runs_the_full_ladder() -> None:
    lad = Ladder(COND)
    lad.open(T0, "CE", 25000, "1", 100.0, tier="T1")
    ev = lad.on_price(at(61), 92.0)
    assert ev.event == "ADD" and lad.adds_used == 1
    # decided once: later adds are not re-checked (no 1-2 add truncation)
    assert lad.on_price(at(62), lad.stop).event == "ADD"
    assert lad.on_price(at(63), lad.stop).event == "ADD" and lad.adds_used == 3


def test_conditional_fast_first_stop_closes_instead_of_averaging() -> None:
    lad = Ladder(COND)
    lad.open(T0, "CE", 25000, "1", 100.0, tier="T1")
    ev = lad.on_price(at(60), 92.0)  # exactly 60 s: not MORE than 60
    assert ev.event == "STOP" and ev.price == 92.0 and ev.lots == 10 and not lad.is_open()
    assert "averaging not allowed" in ev.note and "60s" in ev.note
    assert ev.pnl_rupees == pytest.approx(-8.0 * 10 * 65)


def test_conditional_t2_never_averages() -> None:
    lad = Ladder(COND)
    lad.open(T0, "PE", 25000, "1", 100.0, tier="T2")
    ev = lad.on_price(at(600), 91.0)
    assert ev.event == "STOP" and "tier T2" in ev.note


def test_conditional_unknown_tier_refuses_to_average() -> None:
    lad = Ladder(COND)
    lad.open(T0, "PE", 25000, "1", 100.0)  # tier not supplied
    assert lad.on_price(at(600), 91.0).event == "STOP"


def test_averaging_never_and_always() -> None:
    never = Ladder(replace(COND, averaging="never"))
    never.open(T0, "CE", 25000, "1", 100.0, tier="T1")
    assert never.on_price(at(600), 91.0).event == "STOP"
    always = Ladder(replace(COND, averaging="always"))
    always.open(T0, "CE", 25000, "1", 100.0, tier="T2")
    assert always.on_price(at(1), 91.0).event == "ADD"


def test_unknown_averaging_mode_is_refused_loudly() -> None:
    lad = Ladder(replace(COND, averaging="sometimes"))
    lad.open(T0, "CE", 25000, "1", 100.0, tier="T1")
    with pytest.raises(ValueError):
        lad.on_price(at(100), 91.0)


def live_card(decision: str = "TAKE", **kw: Any) -> dict[str, Any]:
    c = card("ENTER", decision=decision)
    c["live"] = decision == "TAKE"
    c.update(kw)
    return c


def test_live_gate_skips_log_only_and_opens_take(tmp_path: Path) -> None:
    book = PaperBook(replace(CFG, entry_gate="live"), tmp_path, T0.date(), now=Clock())
    act = book.on_scan(T0, live_card("LOG-ONLY"), chain(), 50.0)
    assert act.startswith("ENTER not taken -- LOG-ONLY") and book.snapshot()["position"] is None
    assert rows(book.paths["ladder"]) == []  # a gated card writes no ladder row
    assert book.on_scan(at(300), live_card("TAKE"), chain(), 50.0) == "ENTRY"


def test_cs_window_gate(tmp_path: Path) -> None:
    book = PaperBook(replace(CFG, cs_min=5, cs_max=7), tmp_path, T0.date(), now=Clock())
    assert "confirmation score 8 outside 5-7" in book.on_scan(T0, live_card(cs=8), chain(), 50.0)
    assert "confirmation score None" in book.on_scan(at(300), live_card(), chain(), 50.0)
    assert book.on_scan(at(600), live_card(cs=6), chain(), 50.0) == "ENTRY"


def test_input_gaps_refuse_entry(tmp_path: Path) -> None:
    book = PaperBook(replace(CFG, refuse_input_gaps=True), tmp_path, T0.date(), now=Clock())
    act = book.on_scan(T0, live_card(), chain(), 50.0, {"input_gaps": ["pe_iv", "vix"]})
    assert act == "ENTER not taken -- scoring inputs missing: pe_iv, vix"
    assert book.on_scan(at(300), live_card(spot=25011.0), chain(), 50.0, {"input_gaps": []}) == "ENTRY"


def test_frozen_index_price_refuses_entry(tmp_path: Path) -> None:
    book = PaperBook(replace(CFG, max_frozen_scans=1), tmp_path, T0.date(), now=Clock())
    assert book.on_scan(T0, card("SKIP", decision="SKIP"), chain(), 50.0) == "no entry"  # spot 25010
    act = book.on_scan(at(300), live_card(), chain(), 50.0)  # spot 25010 again
    assert "unchanged for 1 scans" in act and "feed frozen" in act
    assert book.on_scan(at(600), live_card(spot=25012.5), chain(), 50.0) == "ENTRY"


def test_stale_spot_refuses_entry_and_unknown_age_refuses_too(tmp_path: Path) -> None:
    book = PaperBook(replace(CFG, max_spot_age_s=30.0), tmp_path, T0.date(), now=Clock())
    assert "feed stale" in book.on_scan(T0, live_card(), chain(), 50.0, {"spot_age_s": 45.0})
    assert "age unknown" in book.on_scan(at(300), live_card(spot=1.0), chain(), 50.0, {})
    assert book.on_scan(at(600), live_card(spot=2.0), chain(), 50.0, {"spot_age_s": 0.4}) == "ENTRY"


def test_restore_keeps_tier_and_entry_time_for_the_averaging_rule(tmp_path: Path) -> None:
    cfg = replace(CFG, averaging="conditional", avg_min_secs=60.0)
    clock = Clock()
    book = PaperBook(cfg, tmp_path, T0.date(), now=clock)
    book.on_scan(T0, live_card(cs=6), chain(), 50.0)  # tier T1 (card helper)
    book.close()
    clock.t = at(30)
    again = PaperBook(cfg, tmp_path, T0.date(), now=clock)
    assert again.ladder.tier == "T1" and again.ladder.opened_at == T0
    ev = again.on_tick("555", at(90), 70.0)  # 90 s after the ENTRY, not after the restart
    assert ev.event == "ADD"


def test_net_pnl_itemised() -> None:
    ch = {"brokerage_per_order": 20.0, "stt_sell": 0.0015, "exchange": 0.0003503,
          "sebi": 0.000001, "stamp_buy": 0.00003, "gst": 0.18}
    cfg = replace(DEFAULT, charges=ch, slippage_pts=0.25)
    charges, net = net_pnl(cfg, [(150.0, 10)], 153.0, 10)
    buy, sell = 150.25 * 650, 152.75 * 650
    brk, exch, sebi = 40.0, 0.0003503 * (buy + sell), 0.000001 * (buy + sell)
    want = brk + 0.0015 * sell + exch + sebi + 0.00003 * buy + 0.18 * (brk + exch + sebi)
    assert charges == pytest.approx(want, abs=0.01)
    assert net == pytest.approx(sell - buy - want, abs=0.01)
    assert net_pnl(DEFAULT, [(150.0, 10)], 153.0, 10) is None  # no schedule -> no number
    with pytest.raises(ValueError):
        net_pnl(replace(DEFAULT, charges={"gst": 0.18}), [(150.0, 10)], 153.0, 10)


def test_trade_row_carries_net_tier_cs_and_first_stop_secs(tmp_path: Path) -> None:
    ch = {"brokerage_per_order": 20.0, "stt_sell": 0.0015, "exchange": 0.0003503,
          "sebi": 0.000001, "stamp_buy": 0.00003, "gst": 0.18}
    clock = Clock()
    book = PaperBook(replace(CFG, charges=ch), tmp_path, T0.date(), now=clock)
    book.on_scan(T0, live_card(cs=6), chain(), 50.0)
    book.on_tick("555", at(75), 70.0)  # ADD 75 s after entry
    book.on_tick("555", at(80), 78.0)  # TARGET off avg 75
    (row,) = rows(book.paths["trades"])
    assert list(row) == TRADE_COLUMNS
    assert row["entry_tier"] == "T1" and row["entry_cs"] == "6" and row["first_stop_secs"] == "75"
    assert float(row["net_pnl_rupees"]) < float(row["pnl_rupees"]) and float(row["charges_rupees"]) > 0


def test_pre_f123_signal_file_header_is_upgraded_in_place(tmp_path: Path) -> None:
    day_dir = tmp_path / f"{T0:%Y%m%d}"
    day_dir.mkdir()
    old = day_dir / f"iof_signals_{T0:%Y%m%d}.csv"
    old.write_text(",".join(SIGNAL_COLUMNS[:-2]) + "\n" + ",".join(["x"] * (len(SIGNAL_COLUMNS) - 2)) + "\n")
    book = PaperBook(CFG, tmp_path, T0.date(), now=Clock())
    book.on_scan(T0, live_card(cs=5), chain(), 50.0)
    got = rows(old)
    assert list(got[0]) == SIGNAL_COLUMNS and got[0]["cs"] is None and got[1]["cs"] == "5"
