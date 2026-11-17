from __future__ import annotations

import csv
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from test_paper import CFG, T0, Clock, at, card, chain, rows  # noqa: E402

from monitor.analysis import list_days, load_day, summarize, verify_day  # noqa: E402
from monitor.paper import TRADE_COLUMNS, Ladder, PaperBook  # noqa: E402

RULE = {"target_pts": 3.0, "stop_pts": 10.0, "max_adds": 3}
LOT = 10 * 65


# -- excursions ---------------------------------------------------------------


def test_excursions_track_best_and_worst_unrealized_until_target() -> None:
    lad = Ladder(CFG)
    lad.open(T0, "CE", 25050, "1", 100.0)
    lad.on_price(at(1), 102.0)  # +2 -> +1300
    lad.on_price(at(2), 97.0)  # -3 -> -1950
    ev = lad.on_price(at(3), 105.0)  # gaps through the target: marked at the FILL (103), not 105
    assert ev.event == "TARGET"
    assert lad.last_closed == (3.0 * LOT, -3.0 * LOT, True)


def test_excursions_span_adds_using_the_whole_position() -> None:
    lad = Ladder(CFG)
    lad.open(T0, "CE", 25050, "1", 100.0)
    lad.on_price(at(1), 85.0)  # stop 90: marked at 90 on the 10-lot position = -10 pts
    assert lad.adds_used == 1 and lad.avg_entry == 95.0
    ev = lad.on_price(at(2), 98.0)  # target 98 on 20 lots = +3 pts
    assert ev.event == "TARGET"
    assert lad.last_closed == (3.0 * 2 * LOT, -10.0 * LOT, True)


def test_stop_close_has_drawdown_equal_to_loss_and_zero_upside() -> None:
    lad = Ladder(CFG)
    lad.open(T0, "CE", 25050, "1", 100.0)
    for i, px in enumerate((89, 80, 70), start=1):
        lad.on_price(at(i), px)
    ev = lad.on_price(at(9), 1.0)
    assert ev.event == "STOP"
    up, dd, _ = lad.last_closed
    assert up == 0.0 and dd == pytest.approx(ev.pnl_rupees, abs=0.02)


def test_restored_position_flags_partial_excursion() -> None:
    lad = Ladder(CFG)
    lad.restore("CE", 25050, "1", 10, 100.0, 0, T0)
    lad.on_price(at(1), 103.0)
    assert lad.last_closed[2] is False


# -- the book writes the per-trade file ----------------------------------------


def run_win(tmp_path: Path) -> PaperBook:
    clock = Clock()
    book = PaperBook(CFG, tmp_path, T0.date(), now=clock)
    book.on_scan(T0, card("ENTER"), chain(), 50.0)  # CE 25050 @ 80
    for s, px in ((1, 78.0), (2, 82.0), (3, 83.5)):
        clock.t = at(s)
        book.on_tick("555", at(s), px)
    return book


def test_logs_go_to_a_dated_folder_and_trade_row_has_excursions(tmp_path: Path) -> None:
    book = run_win(tmp_path)
    assert book.paths["ladder"].parent == tmp_path / "20261005"
    assert book.paths["trades"].name == "iof_trades_20261005.csv"
    r = rows(book.paths["trades"])
    assert list(r[0]) == TRADE_COLUMNS and len(r) == 1
    assert float(r[0]["pnl_rupees"]) == 3 * LOT
    assert float(r[0]["max_upside_rupees"]) == 3 * LOT
    assert float(r[0]["max_drawdown_rupees"]) == -2 * LOT
    assert r[0]["exit_event"] == "TARGET" and r[0]["excursion_complete"] == "1"


def test_flat_logs_from_before_the_layout_are_adopted(tmp_path: Path) -> None:
    flat = tmp_path / "iof_ladder_20261005.csv"
    flat.write_text("ts_ist,event\nx,y\n")
    book = PaperBook(CFG, tmp_path, T0.date(), now=Clock())
    assert not flat.exists() and book.paths["ladder"].read_text().startswith("ts_ist,event\nx,y")


def test_restart_with_open_position_marks_excursion_partial(tmp_path: Path) -> None:
    clock = Clock()
    book = PaperBook(CFG, tmp_path, T0.date(), now=clock)
    book.on_scan(T0, card("ENTER"), chain(), 50.0)
    book.close()
    clock.t = at(60)
    again = PaperBook(CFG, tmp_path, T0.date(), now=clock)
    assert again.snapshot()["position"]["excursion_complete"] is False
    again.on_tick("555", at(61), 83.5)
    assert rows(again.paths["trades"])[0]["excursion_complete"] == "0"


# -- analysis ------------------------------------------------------------------


def test_list_days_sees_dated_and_flat(tmp_path: Path) -> None:
    (tmp_path / "20261006").mkdir()
    (tmp_path / "20261006" / "iof_signals_20261006.csv").write_text("a\n")
    (tmp_path / "iof_ladder_20261001.csv").write_text("a\n")
    (tmp_path / "20261007").mkdir()  # empty folder: not a day
    assert list_days(tmp_path) == ["20261006", "20261001"]


def test_clean_day_verifies_and_summarizes(tmp_path: Path) -> None:
    run_win(tmp_path).close()
    d = load_day(tmp_path, "20261005")
    checks = {c.name: c for c in verify_day(d, **RULE)}
    assert all(c.status == "PASS" for c in checks.values()), checks
    s = summarize(d)
    assert s["pnl"] == 3 * LOT and s["wins"] == 1 and s["avg_max_drawdown"] == -2 * LOT


def test_tampered_logs_fail_the_right_checks(tmp_path: Path) -> None:
    run_win(tmp_path).close()
    day = tmp_path / "20261005"

    def edit(name: str, col: str, old: str, new: str) -> None:
        p = day / name
        r = list(csv.DictReader(p.open()))
        for row in r:
            if row[col] == old:
                row[col] = new
        with p.open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(r[0]))
            w.writeheader()
            w.writerows(r)

    edit("iof_ladder_20261005.csv", "pnl_rupees", str(float(3 * LOT)), "9999.0")  # P&L no longer recomputes
    edit("iof_signals_20261005.csv", "verdict", "ENTER", "WATCH")  # entry without an ENTER scan
    by = {c.name: c for c in verify_day(load_day(tmp_path, "20261005"), **RULE)}
    assert by["closed P&L = (exit - avg) x lots x lot size"].status == "FAIL"
    assert by["every entry matches its ENTER scan (side, strike, price)"].status == "FAIL"
    assert by["signals and both-sides logs agree"].status == "FAIL"


def test_legacy_day_without_trades_file_has_no_excursions_not_zeros(tmp_path: Path) -> None:
    run_win(tmp_path).close()
    (tmp_path / "20261005" / "iof_trades_20261005.csv").unlink()
    d = load_day(tmp_path, "20261005")
    assert d.trade_rows[0]["max_upside"] is None and summarize(d)["avg_max_upside"] is None
    by = {c.name: c for c in verify_day(d, **RULE)}
    assert by["max upside / drawdown recorded"].status == "SKIP"


def test_stray_lines_in_a_log_are_skipped_and_counted(tmp_path: Path) -> None:
    run_win(tmp_path).close()
    p = tmp_path / "20261005" / "iof_signals_20261005.csv"
    p.write_text(p.read_text() + "some pasted text,,\n")
    d = load_day(tmp_path, "20261005")
    assert d.unreadable_rows == 1 and len(d.signals) == 1


def day_with(tmp_path: Path, day: str, pnls: list[float]) -> None:
    d = tmp_path / day
    d.mkdir()
    (d / f"iof_signals_{day}.csv").write_text("ts_ist,verdict\n")
    hdr = ",".join(TRADE_COLUMNS)
    lines = [hdr]
    ev = ["ts_ist,event,side,strike,price,lots,total_lots,avg_entry,target,stop,adds_used,pnl_rupees,note"]
    for i, p in enumerate(pnls, 1):
        t = f"{day[:4]}-{day[4:6]}-{day[6:]} 10:0{i}:00"
        ev += [f"{t},ENTRY,CE,25000,100,10,10,100,103,92,0,,", f"{t},{'TARGET' if p > 0 else 'STOP'},CE,25000,100,10,0,100,103,92,0,{p},"]
        lines.append(f"{i},{t},{t},CE,25000,10,0,100,{'TARGET' if p > 0 else 'STOP'},100,{p},{max(p, 0) + 50},{min(p, 0) - 100},1")
    (d / f"iof_ladder_{day}.csv").write_text("\n".join(ev) + "\n")
    (d / f"iof_trades_{day}.csv").write_text("\n".join(lines) + "\n")


def test_cumulative_pnl_winrate_and_equity_drawdown(tmp_path: Path) -> None:
    from monitor.analysis import cumulative

    day_with(tmp_path, "20261005", [1000.0, -400.0])
    day_with(tmp_path, "20261006", [-900.0, 300.0])
    c = cumulative([load_day(tmp_path, "20261006"), load_day(tmp_path, "20261005")])  # order-independent
    assert (c["trades"], c["wins"], c["losses"]) == (4, 2, 2) and c["win_rate"] == 50.0
    assert c["pnl"] == 0.0 and c["profit_factor"] == 1.0 and c["avg_win"] == 650.0 and c["avg_loss"] == -650.0
    # curve 1000, 600, -300, 0 -> worst peak-to-trough is 1000 -> -300
    assert c["max_equity_drawdown"] == -1300.0
    assert c["day_pnl"] == {"20261005": 600.0, "20261006": -600.0}
    assert (c["winning_days"], c["losing_days"], c["best_day"], c["worst_day"]) == (1, 1, 600.0, -600.0)
    assert c["worst_trade_drawdown"] == -1000.0  # day 2 trade 1: min(-900, 0) - 100


def test_cumulative_of_nothing_is_none_not_zero(tmp_path: Path) -> None:
    from monitor.analysis import cumulative

    c = cumulative([])
    assert c["trades"] == 0 and c["pnl"] is None and c["win_rate"] is None and c["max_equity_drawdown"] is None


def test_verify_live_gate_does_not_flag_unopened_log_only_cards() -> None:
    from monitor.analysis import DayData, verify_day

    sig = [{"ts_ist": "2026-11-17 10:00:00", "verdict": "ENTER", "decision": "LOG-ONLY", "chosen_side": "CE"}]
    d = DayData(day="20261117", paths={}, signals=sig, both_sides=[], events=[], trades=[], stats={})
    name = "every ENTER scan opened, was refused, or met an open position"
    old = {c.name: c for c in verify_day(d, target_pts=3, stop_pts=8, max_adds=3)}
    new = {c.name: c for c in verify_day(d, target_pts=3, stop_pts=8, max_adds=3, entry_gate="live")}
    assert old[name].status == "WARN" and new[name].status == "PASS"
