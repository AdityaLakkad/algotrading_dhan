"""sma_crossover: the 14s/20s spot-mean crossover strategy, and its wiring."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from algoframework.core.clock import ist_at
from algoframework.core.contracts import (
    Fill,
    Instrument,
    MarketMode,
    Snapshot,
    SourceCapabilities,
    Verdict,
)
from algoframework.core.modes import Mode
from algoframework.data.normalize import normalize_chain
from algoframework.features.base import FeatureFrame
from algoframework.features.standard import build_engine, inputs_for
from algoframework.strategies.base import SessionContext
from algoframework.strategies.sma_crossover.strategy import SmaCrossover

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "dhan"
TS = ist_at(2026, 9, 1, 12, 5)


@pytest.fixture(scope="module")
def snap() -> Snapshot:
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
        candles={},
        market_mode=MarketMode.NORMAL,
        ts=TS,
        source_caps=SourceCapabilities(name="t", granularity=None, fields={}),
    )


def context(**params: object) -> SessionContext:
    return SessionContext(
        trade_date=date(2026, 9, 1),
        underlying="NIFTY",
        config_stamp="e912ba6a",
        lot_size=65,
        session_capital=200_000.0,
        params=dict(params),
    )


def frame(
    snap: Snapshot,
    *,
    sma_fast: float | None = None,
    sma_slow: float | None = None,
    sma_signal: str | None = None,
) -> FeatureFrame:
    """The real engine frame, with the sma_* inputs injected as the runner does."""
    return build_engine().compute(
        inputs_for(snap, sma_fast=sma_fast, sma_slow=sma_slow, sma_signal=sma_signal)
    )


# --- the feature wiring --------------------------------------------------


def test_sma_features_are_unavailable_while_the_windows_warm(snap: Snapshot) -> None:
    f = frame(snap)  # no sma inputs -> still warming
    assert not f.has("sma_fast") and not f.has("sma_slow") and not f.has("sma_signal")
    assert {"sma_fast", "sma_slow", "sma_signal"} <= set(f.degraded_inputs)
    assert f.has("atm_strike"), "the rest of the frame still computes"


def test_sma_features_pass_through_once_warm(snap: Snapshot) -> None:
    f = frame(snap, sma_fast=24000.0, sma_slow=23990.0, sma_signal="golden_cross")
    assert f["sma_fast"] == pytest.approx(24000.0)
    assert f["sma_slow"] == pytest.approx(23990.0)
    assert f["sma_signal"] == "golden_cross"


# --- the strategy ------------------------------------------------------


def test_it_declares_the_sma_features_required_and_is_paper_only() -> None:
    reqs = SmaCrossover().required_features()
    assert {"sma_fast", "sma_slow", "sma_signal", "atm_strike"} <= reqs.required
    assert SmaCrossover().cleared_modes() == frozenset({Mode.PAPER})


def test_it_skips_loudly_while_the_windows_are_warming(snap: Snapshot) -> None:
    s = SmaCrossover()
    d = s.evaluate(snap, frame(snap), s.on_session_start(context()))
    assert d.verdict is Verdict.SKIP
    assert "warming" in d.reasoning["reason"]
    assert set(d.reasoning["missing"]) == {"sma_fast", "sma_slow", "sma_signal"}


def test_no_crossover_is_a_named_skip_not_an_entry(snap: Snapshot) -> None:
    s = SmaCrossover()
    f = frame(snap, sma_fast=24010.0, sma_slow=24000.0, sma_signal="fast_above")
    d = s.evaluate(snap, f, s.on_session_start(context()))
    assert d.verdict is Verdict.SKIP
    assert d.reasoning["reason"] == "no crossover on this snapshot"
    assert d.reasoning["sma_signal"] == "fast_above"
    assert d.reasoning["gap_bps"] == pytest.approx(4.17)  # (24010-24000)/24000 * 1e4, rounded


def test_a_golden_cross_buys_the_atm_call(snap: Snapshot) -> None:
    s = SmaCrossover()
    f = frame(snap, sma_fast=24010.0, sma_slow=24000.0, sma_signal="golden_cross")
    d = s.evaluate(snap, f, s.on_session_start(context(spread_guard_bps=1000.0)))
    assert d.verdict is Verdict.ENTER
    assert d.side is not None and d.side.value == "CE"
    assert d.instrument is not None and d.instrument.option_type == "CE"
    assert d.instrument.lot_size == 65
    assert d.exit_plan is not None
    entry = d.reasoning["entry"]
    assert d.exit_plan.t1 == pytest.approx(entry * (1 + 40 / 10_000))
    assert d.exit_plan.backup_sl == pytest.approx(entry * (1 - 20 / 10_000))
    assert d.exit_plan.max_hold_seconds == pytest.approx(300.0)


def test_a_death_cross_buys_the_atm_put(snap: Snapshot) -> None:
    s = SmaCrossover()
    f = frame(snap, sma_fast=23990.0, sma_slow=24000.0, sma_signal="death_cross")
    d = s.evaluate(snap, f, s.on_session_start(context(spread_guard_bps=1000.0)))
    assert d.verdict is Verdict.ENTER
    assert d.side is not None and d.side.value == "PE"
    assert d.instrument is not None and d.instrument.option_type == "PE"


def test_a_crossover_inside_the_noise_band_is_skipped(snap: Snapshot) -> None:
    """Default min_gap_bps is 0.0 (pure crossover); raising it filters jitter."""
    s = SmaCrossover()
    f = frame(snap, sma_fast=24000.05, sma_slow=24000.0, sma_signal="golden_cross")

    pure = s.evaluate(snap, f, s.on_session_start(context(spread_guard_bps=1000.0)))
    assert pure.verdict is Verdict.ENTER  # ~0.02 bps gap still trades by default

    filtered = s.evaluate(
        snap, f, s.on_session_start(context(spread_guard_bps=1000.0, min_gap_bps=1.0))
    )
    assert filtered.verdict is Verdict.SKIP
    assert filtered.reasoning["reason"] == "crossover within the noise band"


def test_the_spread_guard_refuses_a_leg_it_cannot_win_on(snap: Snapshot) -> None:
    s = SmaCrossover()
    f = frame(snap, sma_fast=24010.0, sma_slow=24000.0, sma_signal="golden_cross")
    # A 1 bps guard: any real spread exceeds it.
    d = s.evaluate(snap, f, s.on_session_start(context(spread_guard_bps=1.0)))
    assert d.verdict is Verdict.SKIP
    assert "spread exceeds the target" in d.reasoning["reason"]
    assert d.reasoning["spread_bps"] >= 1.0


def test_it_is_not_live_eligible_unless_paper_execute_is_set(snap: Snapshot) -> None:
    s = SmaCrossover()
    f = frame(snap, sma_fast=24010.0, sma_slow=24000.0, sma_signal="golden_cross")

    default = s.evaluate(snap, f, s.on_session_start(context(spread_guard_bps=1000.0)))
    assert default.verdict is Verdict.ENTER and default.live_eligible is False

    opted_in = s.evaluate(
        snap, f, s.on_session_start(context(spread_guard_bps=1000.0, paper_execute=True))
    )
    assert opted_in.verdict is Verdict.ENTER and opted_in.live_eligible is True


def test_an_open_position_and_a_repeated_bucket_both_block_entry(snap: Snapshot) -> None:
    s = SmaCrossover()
    f = frame(snap, sma_fast=24010.0, sma_slow=24000.0, sma_signal="golden_cross")
    base = s.on_session_start(context(spread_guard_bps=1000.0))

    assert s.evaluate(snap, f, base.with_(open_position=True)).verdict is Verdict.SKIP
    assert s.evaluate(snap, f, base.with_(last_bucket="2026-09-01T12:05")).verdict is Verdict.SKIP


def test_on_fill_records_the_bucket_and_position() -> None:
    s = SmaCrossover()
    state = s.on_session_start(context())
    instrument = Instrument(
        security_id="sec",
        symbol="NIFTY-24000-CE",
        underlying="NIFTY",
        exchange_segment="NSE_FNO",
        instrument_type="OPTIDX",
        lot_size=65,
        tick_size=0.05,
    )
    fill = Fill(
        fill_id="f1",
        broker_order_id="o1",
        instrument=instrument,
        side="BUY",
        qty=65,
        price=100.0,
        ts=ist_at(2026, 9, 1, 12, 7),
        strategy_tag="sma_crossover",
    )
    new = s.on_fill(fill, pos=None, state=state)  # type: ignore[arg-type]
    assert new.data["open_position"] is True
    assert new.data["last_bucket"] == "2026-09-01T12:05"
