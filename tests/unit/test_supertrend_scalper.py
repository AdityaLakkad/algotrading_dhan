"""Supertrend scalper + the indicators it needs."""

from __future__ import annotations

import json
from datetime import date, timedelta
from itertools import pairwise
from pathlib import Path

import pytest

from algoframework.core.clock import ist_at
from algoframework.core.config import PricingConfig
from algoframework.core.contracts import Candle, MarketMode, Snapshot, SourceCapabilities, Verdict
from algoframework.core.errors import DataError
from algoframework.core.modes import Mode
from algoframework.data.normalize import normalize_candles, normalize_chain
from algoframework.features.indicators import Trend, atr, latest_supertrend, supertrend, true_range
from algoframework.features.standard import build_engine, inputs_for
from algoframework.strategies.base import SessionContext
from algoframework.strategies.supertrend_scalper.strategy import SupertrendScalper

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "dhan"
TS = ist_at(2026, 8, 27, 12, 5)
PRICING = PricingConfig(
    risk_free_rate=0.07,
    dividend_yield=0.0,
    day_count="calendar_365",
    expiry_time_ist="15:30",
    iv_price_basis="mid",
    iv_solver_min=1e-4,
    iv_solver_max=5.0,
    iv_solver_tolerance=1e-8,
)


def bar(o: float, h: float, low: float, c: float, i: int = 0) -> Candle:
    t = ist_at(2026, 8, 27, 9, 15) + timedelta(minutes=5 * i)
    return Candle(
        ts_open=t, ts_close=t + timedelta(minutes=5), open=o, high=h, low=low, close=c, volume=1000
    )


@pytest.fixture(scope="module")
def real_bars() -> tuple[Candle, ...]:
    return normalize_candles(
        json.loads((FIXTURES / "intraday_index_5m.json").read_text()), interval_seconds=300
    )


@pytest.fixture(scope="module")
def snap(real_bars: tuple[Candle, ...]) -> Snapshot:
    chain = normalize_chain(
        json.loads((FIXTURES / "chain_nifty_20260901.json").read_text()),
        underlying="NIFTY",
        expiry=date(2026, 9, 1),
        ts_receive=TS,
    )
    return Snapshot(
        underlying="NIFTY",
        spot=chain.spot,
        vix=14.0,
        chain=chain.quotes,
        candles={"5m": real_bars},
        market_mode=MarketMode.NORMAL,
        ts=TS,
        source_caps=SourceCapabilities(name="t", granularity=None, fields={}),
    )


def context(**params: object) -> SessionContext:
    return SessionContext(
        trade_date=date(2026, 8, 27),
        underlying="NIFTY",
        config_stamp="e912ba6a",
        lot_size=65,
        session_capital=200_000.0,
        params=dict(params),
    )


# --- indicators -----------------------------------------------------------


def test_true_range_uses_the_previous_close() -> None:
    prev = bar(100, 102, 98, 101, 0)
    gap_up = bar(110, 112, 109, 111, 1)
    assert true_range(gap_up, prev) == pytest.approx(11.0)  # high 112 - prev close 101
    assert true_range(prev, None) == pytest.approx(4.0)  # first bar: own range


def test_atr_refuses_insufficient_history() -> None:
    """An ATR over fewer bars than its period is a different indicator."""
    with pytest.raises(DataError, match="needs 10 bars"):
        atr(tuple(bar(100, 101, 99, 100, i) for i in range(5)), 10)


def test_supertrend_on_real_nifty_bars(real_bars: tuple[Candle, ...]) -> None:
    points = supertrend(real_bars, period=10, multiplier=3.0)
    assert len(points) == len(real_bars)
    flips = [p for p in points if p.flipped]
    # 110 bars over two sessions. A handful of flips is the whole point of the
    # band carry-forward -- dozens would mean the bands are jittering.
    assert 1 <= len(flips) <= 12, f"{len(flips)} flips suggests unstable bands"


def test_supertrend_value_tracks_the_active_band(real_bars: tuple[Candle, ...]) -> None:
    for point in supertrend(real_bars, period=10, multiplier=3.0):
        expected = point.lower if point.trend is Trend.UP else point.upper
        assert point.value == expected


def test_supertrend_flags_the_flip_bar_only(real_bars: tuple[Candle, ...]) -> None:
    points = supertrend(real_bars, period=10)
    for prev, cur in pairwise(points):
        assert cur.flipped == (cur.trend is not prev.trend)


def test_latest_supertrend_is_none_without_enough_history() -> None:
    """None, not a partial reading (GUARDRAILS.md I4)."""
    assert latest_supertrend(tuple(bar(100, 101, 99, 100, i) for i in range(5)), period=10) is None


def test_a_steady_uptrend_reads_up() -> None:
    bars = tuple(bar(100 + i, 101 + i, 99 + i, 100.9 + i, i) for i in range(40))
    point = latest_supertrend(bars, period=10, multiplier=3.0)
    assert point is not None and point.trend is Trend.UP


# --- the feature wiring ---------------------------------------------------


def test_supertrend_and_iv_compute_from_a_snapshot(snap: Snapshot) -> None:
    frame = build_engine().compute(inputs_for(snap, y_close=24185.0, pricing=PRICING))
    assert frame.has("supertrend") and frame.has("iv") and frame.has("atm_strike")
    assert 1.0 < frame["iv"] < 200.0, "IV should be in percentage points, not a decimal"


def test_iv_is_unavailable_without_a_pricing_ruling(snap: Snapshot) -> None:
    """docs/FINDINGS.md F-013. No `pricing:` block means no IV -- NAMED, not zero.

    Broker IV is not substituted: GUARDRAILS.md section 2 rule 11.
    """
    frame = build_engine().compute(inputs_for(snap, y_close=24185.0, pricing=None))
    assert not frame.has("iv")
    assert "iv" in frame.degraded_inputs
    assert frame.has("supertrend"), "the rest must still compute"


def test_supertrend_is_unavailable_without_candles(snap: Snapshot) -> None:
    bare = Snapshot(
        underlying=snap.underlying,
        spot=snap.spot,
        vix=snap.vix,
        chain=snap.chain,
        candles={},
        market_mode=snap.market_mode,
        ts=snap.ts,
        source_caps=snap.source_caps,
    )
    frame = build_engine().compute(inputs_for(bare, y_close=24185.0, pricing=PRICING))
    assert not frame.has("supertrend")


# --- the strategy ---------------------------------------------------------


def test_it_declares_iv_and_supertrend_as_required() -> None:
    """So a source that cannot supply them refuses the session at 09:00."""
    reqs = SupertrendScalper().required_features()
    assert {"supertrend", "iv", "atm_strike"} <= reqs.required
    assert SupertrendScalper().cleared_modes() == frozenset({Mode.PAPER})


def test_the_spread_guard_refuses_a_leg_it_cannot_win_on(snap: Snapshot) -> None:
    """Measured: median NIFTY spread 23.7 bps against a 20 bps target.

    Without this guard the strategy enters trades that are under water on
    entry and must clear the spread twice to pay.
    """
    frame = build_engine().compute(inputs_for(snap, y_close=24185.0, pricing=PRICING))
    strategy = SupertrendScalper()
    decision = strategy.evaluate(snap, frame, strategy.on_session_start(context()))
    assert decision.verdict is Verdict.SKIP
    assert "spread exceeds the target" in decision.reasoning["reason"]
    assert decision.reasoning["spread_bps"] > decision.reasoning["target_bps"]


def test_widening_the_guard_produces_a_full_entry(snap: Snapshot) -> None:
    """The operator CHOOSING to trade through the spread is a config decision."""
    frame = build_engine().compute(inputs_for(snap, y_close=24185.0, pricing=PRICING))
    strategy = SupertrendScalper()
    state = strategy.on_session_start(context(spread_guard_bps=100.0))
    decision = strategy.evaluate(snap, frame, state)

    assert decision.verdict is Verdict.ENTER
    assert decision.exit_plan is not None
    entry = decision.reasoning["entry"]
    plan = decision.exit_plan
    assert plan.t1 == pytest.approx(entry * 1.0020)  # 20 bps
    assert plan.backup_sl == pytest.approx(entry * 0.9990)  # 10 bps
    assert plan.max_hold_seconds == pytest.approx(3.0 * frame["iv"], rel=1e-6)


def test_the_hold_is_three_times_iv_in_seconds(snap: Snapshot) -> None:
    """The specification, asserted directly. IV ~11.1 -> hold ~33s."""
    frame = build_engine().compute(inputs_for(snap, y_close=24185.0, pricing=PRICING))
    strategy = SupertrendScalper()
    decision = strategy.evaluate(
        snap, frame, strategy.on_session_start(context(spread_guard_bps=100.0))
    )
    assert decision.exit_plan is not None
    hold = decision.exit_plan.max_hold_seconds
    assert hold is not None
    assert hold == pytest.approx(3.0 * frame["iv"])
    assert 20 < hold < 60, "expected tens of seconds"


def test_the_hold_is_shorter_than_the_stop_evaluators_resolution(snap: Snapshot) -> None:
    """The design tension, pinned as a test rather than left in prose.

    Stops evaluate on 5m CLOSES (GUARDRAILS.md I5, defect A2). A ~33 second
    hold ends four and a half minutes before the stop can be checked, so
    `max_hold_seconds` is the real exit and the 10 bps stop is advisory.
    """
    frame = build_engine().compute(inputs_for(snap, y_close=24185.0, pricing=PRICING))
    strategy = SupertrendScalper()
    decision = strategy.evaluate(
        snap, frame, strategy.on_session_start(context(spread_guard_bps=100.0))
    )
    assert decision.exit_plan is not None
    hold = decision.exit_plan.max_hold_seconds
    assert hold is not None
    assert hold < 300, (
        "if this ever exceeds 300s the 5m stop becomes reachable and the "
        "caveat in the module docstring can be removed"
    )


def test_one_entry_per_five_minute_bucket(snap: Snapshot) -> None:
    frame = build_engine().compute(inputs_for(snap, y_close=24185.0, pricing=PRICING))
    strategy = SupertrendScalper()
    state = strategy.on_session_start(context(spread_guard_bps=100.0))

    first = strategy.evaluate(snap, frame, state)
    assert first.verdict is Verdict.ENTER

    # Same bucket -> refused.
    state = state.with_(last_bucket="2026-08-27T12:05")
    assert strategy.evaluate(snap, frame, state).verdict is Verdict.SKIP


def test_an_open_position_blocks_a_new_entry(snap: Snapshot) -> None:
    frame = build_engine().compute(inputs_for(snap, y_close=24185.0, pricing=PRICING))
    strategy = SupertrendScalper()
    state = strategy.on_session_start(context(spread_guard_bps=100.0)).with_(open_position=True)
    assert strategy.evaluate(snap, frame, state).verdict is Verdict.SKIP


def test_it_skips_loudly_when_iv_is_unavailable(snap: Snapshot) -> None:
    """F-013 unresolved -> no IV -> a named SKIP, never a guessed hold."""
    frame = build_engine().compute(inputs_for(snap, y_close=24185.0, pricing=None))
    strategy = SupertrendScalper()
    decision = strategy.evaluate(
        snap, frame, strategy.on_session_start(context(spread_guard_bps=100.0))
    )
    assert decision.verdict is Verdict.SKIP
    assert "iv" in decision.reasoning["missing"]
    assert "iv" in decision.degraded_inputs


def test_it_is_never_live_eligible_by_default(snap: Snapshot) -> None:
    frame = build_engine().compute(inputs_for(snap, y_close=24185.0, pricing=PRICING))
    strategy = SupertrendScalper()
    decision = strategy.evaluate(
        snap, frame, strategy.on_session_start(context(spread_guard_bps=100.0))
    )
    assert decision.live_eligible is False


def test_the_side_follows_the_supertrend_direction(snap: Snapshot) -> None:
    frame = build_engine().compute(inputs_for(snap, y_close=24185.0, pricing=PRICING))
    strategy = SupertrendScalper()
    decision = strategy.evaluate(
        snap, frame, strategy.on_session_start(context(spread_guard_bps=100.0))
    )
    assert decision.side is not None
    expected = "CE" if frame["supertrend"].trend is Trend.UP else "PE"
    assert decision.side.value == expected
