"""The averaging-ladder paper experiment (operator, 2026-09-27).

Target +Rs3 / stop -Rs8 off the *average* entry, averaging down 3 times, the
4th stop flat. Simulated only -- it places no orders.
"""

from __future__ import annotations

import csv
from datetime import date, timedelta
from pathlib import Path

from algoframework.core.clock import ist_at
from algoframework.core.contracts import (
    Candle,
    Decision,
    MarketMode,
    OptionQuote,
    Snapshot,
    SourceCapabilities,
    Verdict,
)
from algoframework.execution.paper_ladder import (
    COLUMNS,
    Ladder,
    LadderConfig,
    LadderCsvWriter,
    PaperLadderRunner,
)

T0 = ist_at(2026, 9, 25, 9, 20, 0)
CFG = LadderConfig(lots=10, target_rupees=3.0, stop_rupees=8.0, max_adds=3)
LOT = 65


def _c(n: int, high: float, low: float, close: float) -> Candle:
    """The n-th 5m bar after T0."""
    ts_close = T0 + timedelta(minutes=5 * n)
    return Candle(
        ts_open=ts_close - timedelta(minutes=5),
        ts_close=ts_close,
        open=close,
        high=high,
        low=low,
        close=close,
        volume=1000,
    )


def _ladder() -> Ladder:
    lad = Ladder(CFG, LOT)
    lad.open(T0, "CE", 23100.0, 100.0)
    return lad


# -- the levels --------------------------------------------------------------


def test_opening_strikes_target_and_stop_off_entry() -> None:
    lad = _ladder()
    assert lad.is_open()
    assert lad.avg_entry == 100.0
    assert lad.target == 103.0
    assert lad.stop == 92.0
    assert lad.total_lots == 10


def test_a_quiet_candle_does_nothing() -> None:
    lad = _ladder()
    assert lad.on_candles([_c(1, high=102.0, low=93.0, close=97.0)]) == []
    assert lad.is_open() and lad.adds_used == 0


def test_target_closes_the_whole_position_at_the_target() -> None:
    lad = _ladder()
    (ev,) = lad.on_candles([_c(1, high=104.0, low=99.0, close=103.5)])
    assert ev.event == "TARGET"
    assert ev.price == 103.0
    assert ev.lots == 10
    assert ev.pnl_rupees == 3.0 * 10 * LOT
    assert not lad.is_open()


# -- the ladder --------------------------------------------------------------


def test_a_stop_averages_down_and_re_strikes_off_the_new_average() -> None:
    lad = _ladder()
    (ev,) = lad.on_candles([_c(1, high=101.0, low=91.0, close=92.5)])
    assert ev.event == "ADD"
    assert ev.price == 92.0  # added AT the stop
    assert ev.lots == 10  # the same count each time
    assert lad.total_lots == 20
    assert lad.avg_entry == 96.0  # (100 + 92) / 2
    assert lad.target == 99.0  # avg + 3
    assert lad.stop == 88.0  # avg - 8
    assert lad.adds_used == 1


def test_three_adds_then_the_fourth_stop_flattens() -> None:
    lad = _ladder()
    events = lad.on_candles(
        [
            _c(1, high=101.0, low=91.0, close=92.5),  # stop 92 -> add, avg 96
            _c(2, high=97.0, low=87.0, close=88.5),  # stop 88 -> add, avg 93.33
            _c(3, high=94.0, low=84.0, close=85.5),  # stop 85.33 -> add, avg 91.33
            _c(4, high=92.0, low=82.0, close=83.0),  # stop 83.33 -> FLAT
        ]
    )
    assert [e.event for e in events] == ["ADD", "ADD", "ADD", "STOP"]
    assert [e.avg_entry for e in events] == [96.0, 93.33, 91.33, 91.33]
    assert events[-1].adds_used == 3
    assert events[-1].lots == 40
    assert events[-1].price == 83.33
    assert events[-1].pnl_rupees == round((83.33 - 91.33) * 40 * LOT, 2)
    assert not lad.is_open()


def test_a_target_after_an_add_uses_the_new_average() -> None:
    lad = _ladder()
    events = lad.on_candles(
        [
            _c(1, high=101.0, low=91.0, close=92.5),  # add -> avg 96, target 99
            _c(2, high=99.5, low=95.0, close=99.2),  # 99.5 >= 99 -> TARGET
        ]
    )
    assert [e.event for e in events] == ["ADD", "TARGET"]
    assert events[1].price == 99.0
    assert events[1].pnl_rupees == round((99.0 - 96.0) * 20 * LOT, 2)


def test_target_and_stop_in_one_candle_is_ambiguous_and_settles_at_the_close() -> None:
    lad = _ladder()
    (ev,) = lad.on_candles([_c(1, high=105.0, low=90.0, close=98.0)])
    assert ev.event == "AMBIGUOUS"
    assert ev.price == 98.0
    assert ev.pnl_rupees == round((98.0 - 100.0) * 10 * LOT, 2)
    assert not lad.is_open()


def test_candles_at_or_before_entry_are_not_replayed() -> None:
    """The bar that was already closed when we entered must not trigger."""
    lad = _ladder()
    stale = Candle(
        ts_open=T0 - timedelta(minutes=5),
        ts_close=T0,
        open=100.0,
        high=120.0,
        low=80.0,
        close=100.0,
        volume=1,
    )
    assert lad.on_candles([stale]) == []
    assert lad.is_open() and lad.adds_used == 0


def test_a_consumed_candle_is_not_processed_twice() -> None:
    lad = _ladder()
    c1 = _c(1, high=101.0, low=91.0, close=92.5)
    assert len(lad.on_candles([c1])) == 1
    assert lad.on_candles([c1]) == []  # the same series, re-fetched next scan
    assert lad.adds_used == 1


def test_eod_flattens_at_the_given_price() -> None:
    lad = _ladder()
    ev = lad.flatten(T0 + timedelta(hours=6), 97.5, note="session end")
    assert ev is not None
    assert ev.event == "EOD"
    assert ev.pnl_rupees == round((97.5 - 100.0) * 10 * LOT, 2)
    assert not lad.is_open()
    assert lad.flatten(T0, 97.5) is None  # nothing left to flatten


# -- the runner --------------------------------------------------------------


def _leg_quote(ltp: float) -> OptionQuote:
    return OptionQuote(
        security_id="46991",
        underlying="NIFTY",
        strike=23100.0,
        option_type="CE",
        expiry=date(2026, 10, 1),
        ltp=ltp,
        prev_close=95.0,
        bid=ltp - 0.1,
        ask=ltp + 0.1,
        bid_qty=300,
        ask_qty=300,
        oi=1_000_000,
        oi_prev=900_000,
        volume=5_000_000,
        iv_broker=12.0,
        ts_exchange=None,
        ts_receive=T0,
    )


def _snap(ts_offset_min: int = 0, candles: tuple[Candle, ...] = ()) -> Snapshot:
    return Snapshot(
        underlying="NIFTY",
        spot=23100.0,
        vix=None,
        chain={(23100.0, "CE"): _leg_quote(97.0)},
        candles={"opt:23100:CE": candles},
        market_mode=MarketMode.NORMAL,
        ts=T0 + timedelta(minutes=ts_offset_min),
        source_caps=SourceCapabilities(name="t", granularity=None, fields={}),
    )


def _decision(verdict: str, entry: float | None = 100.0) -> Decision:
    return Decision(
        verdict=Verdict.ENTER if verdict == "ENTER" else Verdict.WATCH,
        side=None,
        instrument=None,
        size_lots=0,
        exit_plan=None,
        degraded_inputs=(),
        reasoning={
            "verdict": verdict,
            "side": "CE",
            "atm_strike": 23100.0,
            "entry_ref": entry,
        },
        config_stamp="s",
    )


def _runner(tmp_path: Path) -> tuple[PaperLadderRunner, Path]:
    p = tmp_path / "ladder.csv"
    return PaperLadderRunner(CFG, LOT, LadderCsvWriter(p)), p


def test_runner_opens_on_enter_and_ignores_further_enters(tmp_path: Path) -> None:
    runner, _ = _runner(tmp_path)
    (ev,) = runner.on_card(_snap(), _decision("ENTER"))
    assert ev.event == "ENTRY" and ev.price == 100.0
    # A second ENTER while open must not stack a position.
    assert runner.on_card(_snap(5), _decision("ENTER")) == []
    assert runner.ladder.total_lots == 10


def test_runner_does_not_open_on_watch(tmp_path: Path) -> None:
    runner, _ = _runner(tmp_path)
    assert runner.on_card(_snap(), _decision("WATCH")) == []
    assert not runner.ladder.is_open()


def test_runner_refuses_an_enter_with_no_entry_price(tmp_path: Path) -> None:
    """GUARDRAILS rule 2: an absent price is a refusal, never a fabricated 0."""
    runner, path = _runner(tmp_path)
    (ev,) = runner.on_card(_snap(), _decision("ENTER", entry=None))
    assert ev.event == "REFUSED"
    assert ev.price is None
    assert not runner.ladder.is_open()
    row = next(iter(csv.DictReader(path.open())))
    assert row["event"] == "REFUSED" and row["price"] == ""


def test_runner_walks_the_legs_candles_on_later_scans(tmp_path: Path) -> None:
    runner, path = _runner(tmp_path)
    runner.on_card(_snap(), _decision("ENTER"))
    evs = runner.on_card(
        _snap(10, (_c(1, 101.0, 91.0, 92.5), _c(2, 98.0, 95.0, 96.0))), _decision("WATCH")
    )
    assert [e.event for e in evs] == ["ADD"]
    rows = list(csv.DictReader(path.open()))
    assert [r["event"] for r in rows] == ["ENTRY", "ADD"]
    assert rows[1]["avg_entry"] == "96.0" and rows[1]["stop"] == "88.0"


def test_runner_flattens_at_eod_on_the_last_candle_close(tmp_path: Path) -> None:
    runner, _ = _runner(tmp_path)
    runner.on_card(_snap(), _decision("ENTER"))
    ev = runner.flatten(_snap(300, (_c(1, 101.0, 95.0, 96.5),)), note="session end")
    assert ev is not None and ev.event == "EOD" and ev.price == 96.5


def test_runner_falls_back_to_the_chain_ltp_when_the_leg_has_no_candles(tmp_path: Path) -> None:
    runner, _ = _runner(tmp_path)
    runner.on_card(_snap(), _decision("ENTER"))
    ev = runner.flatten(_snap(300), note="session end")
    assert ev is not None and ev.event == "EOD" and ev.price == 97.0


def test_runner_refuses_to_price_an_eod_flatten_it_cannot_price(tmp_path: Path) -> None:
    runner, _ = _runner(tmp_path)
    runner.on_card(_snap(), _decision("ENTER"))
    bare = Snapshot(
        underlying="NIFTY",
        spot=23100.0,
        vix=None,
        chain={},
        candles={},
        market_mode=MarketMode.NORMAL,
        ts=T0 + timedelta(hours=6),
        source_caps=SourceCapabilities(name="t", granularity=None, fields={}),
    )
    ev = runner.flatten(bare, note="session end")
    assert ev is not None and ev.event == "REFUSED" and ev.price is None
    assert runner.ladder.is_open()  # left open, unpriced -- not closed at a guess


def test_csv_header_written_once(tmp_path: Path) -> None:
    p = tmp_path / "l.csv"
    w = LadderCsvWriter(p)
    r = PaperLadderRunner(CFG, LOT, w)
    r.on_card(_snap(), _decision("ENTER"))
    w.close()
    w2 = LadderCsvWriter(p)
    PaperLadderRunner(CFG, LOT, w2).on_card(_snap(), _decision("ENTER"))
    w2.close()
    lines = p.read_text().splitlines()
    assert lines[0] == ",".join(COLUMNS)
    assert len(lines) == 3


def test_config_comes_from_params_with_the_operator_numbers() -> None:
    cfg = LadderConfig.from_params(
        {"enabled": True, "lots": 10, "target_rupees": 3.0, "stop_rupees": 8.0, "max_adds": 3}
    )
    assert (cfg.lots, cfg.target_rupees, cfg.stop_rupees, cfg.max_adds) == (10, 3.0, 8.0, 3)


# -- the ladder buys the card's trade leg, not the scored ATM leg -------
# Operator, 2026-09-27 (F-116). Scoring reads ATM; the ladder buys one step ITM.


def _decision_with_leg(**leg: object) -> Decision:
    d = _decision("ENTER")
    r = dict(d.reasoning)
    r["trade_leg"] = {
        "strike": 23050.0,
        "side": "CE",
        "security_id": "23050CE",
        "entry": 118.0,
        "atm_strike": 23100.0,
        "offset_steps": -1,
        "selection": "itm_1",
        **leg,
    }
    return Decision(
        verdict=Verdict.ENTER,
        side=None,
        instrument=None,
        size_lots=0,
        exit_plan=None,
        degraded_inputs=(),
        reasoning=r,
        config_stamp="s",
    )


def test_the_ladder_opens_on_the_trade_leg_not_the_atm_leg(tmp_path: Path) -> None:
    runner, path = _runner(tmp_path)
    (ev,) = runner.on_card(_snap(), _decision_with_leg())
    assert ev.strike == 23050.0  # the ITM leg, NOT the 23100 ATM
    assert ev.price == 118.0  # its own LTP, not the ATM entry_ref of 100
    assert runner.ladder.target == 121.0 and runner.ladder.stop == 110.0
    row = next(iter(csv.DictReader(path.open())))
    assert row["strike"] == "23050"


def test_a_refused_trade_leg_never_falls_back_to_atm(tmp_path: Path) -> None:
    runner, path = _runner(tmp_path)
    d = _decision("ENTER")  # carries atm_strike 23100 + entry_ref 100
    r = dict(d.reasoning)
    r["trade_leg_refused"] = "no quote for 23050 CE (ATM 23100 -1 step)"
    refused = Decision(
        verdict=Verdict.ENTER,
        side=None,
        instrument=None,
        size_lots=0,
        exit_plan=None,
        degraded_inputs=(),
        reasoning=r,
        config_stamp="s",
    )
    (ev,) = runner.on_card(_snap(), refused)
    assert ev.event == "REFUSED"
    assert not runner.ladder.is_open()  # no ATM fallback
    row = next(iter(csv.DictReader(path.open())))
    assert "trade leg refused" in row["note"] and row["strike"] == ""


def test_the_ladder_tracks_the_trade_legs_own_candles(tmp_path: Path) -> None:
    """The open leg's candles are keyed by the TRADED strike, not the ATM."""
    runner, _ = _runner(tmp_path)
    runner.on_card(_snap(), _decision_with_leg())
    snap = Snapshot(
        underlying="NIFTY",
        spot=23100.0,
        vix=None,
        chain={(23100.0, "CE"): _leg_quote(97.0)},
        candles={
            "opt:23100:CE": (_c(1, 200.0, 1.0, 100.0),),  # the ATM leg -- must be ignored
            "opt:23050:CE": (_c(1, 119.0, 109.0, 110.5),),  # low 109 <= stop 110
        },
        market_mode=MarketMode.NORMAL,
        ts=T0 + timedelta(minutes=10),
        source_caps=SourceCapabilities(name="t", granularity=None, fields={}),
    )
    (ev,) = runner.on_card(snap, _decision("WATCH"))
    assert ev.event == "ADD"
    assert ev.price == 110.0  # the ITM leg's stop, not the ATM leg's
    assert runner.ladder.avg_entry == 114.0  # (118 + 110) / 2


def test_a_strategy_with_no_trade_leg_still_trades_what_it_scored(tmp_path: Path) -> None:
    runner, _ = _runner(tmp_path)
    (ev,) = runner.on_card(_snap(), _decision("ENTER"))
    assert ev.strike == 23100.0 and ev.price == 100.0
