"""Chain, candle and session features. PLAN.md Phase 2 acceptance."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from algoframework.core.clock import SimClock, ist_at
from algoframework.core.contracts import Candle
from algoframework.core.errors import DataError
from algoframework.data.normalize import normalize_chain
from algoframework.features import candles as C
from algoframework.features import chain as CH
from algoframework.features import guards
from algoframework.features.base import FeatureEngine, FeatureSpec
from algoframework.features.session import SessionBaselines, capture_once, load

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "dhan"


@pytest.fixture(scope="module")
def live_chain():  # type: ignore[no-untyped-def]
    return normalize_chain(
        json.loads((FIXTURES / "chain_nifty_20260901.json").read_text()),
        underlying="NIFTY",
        expiry=date(2026, 9, 1),
        ts_receive=ist_at(2026, 8, 27, 12, 5),
    )


def bar(volume: int | None, i: int = 0, *, o: float = 100.0, c: float = 100.5) -> Candle:
    t = ist_at(2026, 8, 27, 9, 15 + 5 * i)
    return Candle(ts_open=t, ts_close=t, open=o, high=101.0, low=99.0, close=c, volume=volume)


# --- ACCEPTANCE: the four OI guard cases, exactly ------------------------


@pytest.mark.parametrize(
    ("label", "oi_prev", "oi", "want"),
    [
        ("healthy base", 1_000_000, 1_050_000, 5.0),
        ("thin base, small dOI", 50_000, 58_000, 0.0),
        ("thin base, real dOI", 50_000, 200_000, 100.0),
        ("zero base, tiny OI", 0, 5, 0.0),
        ("zero base, real OI", 0, 50_000, 100.0),
    ],
)
def test_oi_guard_table_reproduces_exactly(label: str, oi_prev: int, oi: int, want: float) -> None:
    """PLAN.md Phase 2: "All four OI guard cases produce the table's outputs
    exactly" -- the strategy spec, all five rows."""
    assert guards.oi_change_pct(oi, oi_prev) == pytest.approx(want), label


def test_zero_base_is_evaluated_before_thin_base() -> None:
    """F-024: the rows are not disjoint and no order is stated.

    A zero base IS a thin base, and the thin-base branch divides by it. Any
    order that tests thin-base first raises ZeroDivisionError here.
    """
    assert guards.oi_change_pct(50_000, 0) == 100.0
    assert guards.oi_change_pct(5, 0) == 0.0


def test_absent_oi_is_none_not_zero() -> None:
    """GUARDRAILS.md I4. The manual never contemplates a missing OI."""
    assert guards.oi_change_pct(None, 100) is None
    assert guards.oi_change_pct(100, None) is None


# --- ACCEPTANCE: pcr guards ----------------------------------------------


def test_pcr_guards_match_the_manual() -> None:
    """PLAN.md: "CE <= 0 -> 1.0 if PE <= 0 else 9.99"."""
    assert guards.pcr(0, 0) == 1.0
    assert guards.pcr(0, 500_000) == 9.99
    assert guards.pcr(1_000_000, 870_000) == pytest.approx(0.87)


def test_pcr_on_the_live_chain_is_plausible(live_chain) -> None:  # type: ignore[no-untyped-def]
    assert 0.1 < CH.pcr(live_chain.quotes) < 5.0


# --- ACCEPTANCE: vol_velocity and closed() -------------------------------


def test_vol_velocity_worked_example() -> None:
    """PLAN.md: "240,000/100,000 = 2.40"."""
    bars = tuple(bar(v, i) for i, v in enumerate([100_000] * 5 + [240_000]))
    assert C.vol_velocity(bars) == pytest.approx(2.40)


def test_vol_velocity_is_zero_below_six_closed_bars() -> None:
    """PLAN.md: "0.0 with < 6 closed bars".

    The 0.0 is load-bearing: AT6 fires whenever vv < 1.5, so an early session
    refuses to trade live until participation can be measured.
    """
    assert C.vol_velocity(tuple(bar(100_000, i) for i in range(5))) == 0.0


def test_closed_returns_empty_below_two_bars() -> None:
    """PLAN.md: "closed() -> [] when len < 2; 7 bars -> 6 closed"."""
    assert C.closed(()) == ()
    assert C.closed((bar(1),)) == ()
    assert len(C.closed(tuple(bar(1, i) for i in range(7)))) == 7


def test_the_slicing_bug_cannot_recur() -> None:
    """PLAN.md: "Explicit test that the [:-0] slicing bug cannot recur".

    `[:-0]` returned the WHOLE list instead of dropping the last element,
    silently zeroing HV30 every session. There is no slice in closed() at all.
    """
    bars = tuple(bar(1, i) for i in range(7))
    assert len(C.closed(bars)) == len(bars)
    assert C.closed(bars)[-1] is bars[-1]
    assert C.closed(bars[:1]) == ()


# --- body_ratio is BLOCKED, and must say so ------------------------------


def test_body_ratio_refuses_because_no_spec_defines_it() -> None:
    """No strategy spec defines body_ratio, and a wrong reading would be
    undetectably wrong -- it produces a plausible number in [0, 1] either way."""
    with pytest.raises(NotImplementedError, match="body_ratio is undefined"):
        C.body_ratio(bar(1))


def test_body_and_range_are_available_because_they_are_unambiguous() -> None:
    body, rng = C.body_and_range(bar(1, o=100.0, c=100.5))
    assert body == pytest.approx(0.5)
    assert rng == pytest.approx(2.0)


# --- hv30 -----------------------------------------------------------------


def test_hv30_is_zero_below_fifteen_closes() -> None:
    assert C.hv30(tuple(float(i) for i in range(1, 15))) == 0.0


def test_hv30_of_a_flat_series_is_zero_volatility() -> None:
    assert C.hv30(tuple([24000.0] * 31)) == pytest.approx(0.0)


def test_hv30_scales_with_dispersion() -> None:
    calm = tuple(24000.0 + (i % 2) * 10 for i in range(31))
    wild = tuple(24000.0 + (i % 2) * 300 for i in range(31))
    assert C.hv30(wild) > C.hv30(calm) > 0


# --- chain features on real data -----------------------------------------


def test_atm_and_max_pain_on_the_live_chain(live_chain) -> None:  # type: ignore[no-untyped-def]
    atm = CH.atm_strike(live_chain.quotes, live_chain.spot)
    assert atm is not None and abs(atm - live_chain.spot) <= 50.0
    mp = CH.max_pain(live_chain.quotes)
    assert abs(mp - live_chain.spot) < 2000.0, "max pain should be near spot on a live chain"


def test_max_pain_empty_chain_is_zero() -> None:
    assert CH.max_pain({}) == 0.0


def test_atm_tie_breaks_to_the_lower_strike(live_chain) -> None:  # type: ignore[no-untyped-def]
    """F-015: the manual never defines ATM. Deterministic, not dict-order."""
    strikes = sorted({k for k, _ in live_chain.quotes})
    midpoint = (strikes[10] + strikes[11]) / 2
    assert CH.atm_strike(live_chain.quotes, midpoint) == strikes[10]


def test_oi_concentration_falls_back_with_thin_neighbours(live_chain) -> None:  # type: ignore[no-untyped-def]
    """the strategy spec: < 2 live neighbours -> 1.0."""
    lone = {k: v for k, v in live_chain.quotes.items() if k[0] == 24150.0}
    assert CH.oi_concentration(lone, 24150.0, step=50.0) == 1.0


def test_straddle_needs_both_legs(live_chain) -> None:  # type: ignore[no-untyped-def]
    assert CH.straddle(live_chain.quotes, 24150.0) is not None
    assert CH.straddle(live_chain.quotes, 99999.0) is None


# --- ACCEPTANCE: session baselines ---------------------------------------


def test_baselines_survive_a_process_restart(tmp_path: Path) -> None:
    """PLAN.md: "Session baselines survive a process restart"."""
    clock = SimClock(ist_at(2026, 8, 31, 9, 16))
    cand = SessionBaselines(
        trade_date=date(2026, 8, 31),
        underlying="NIFTY",
        captured_at=clock.now(),
        iv_base_ce=15.0,
        iv_base_pe=15.2,
        y_close=24290.0,
        regime="B",
    )
    capture_once(cand, clock=clock, state_dir=tmp_path)
    reloaded = load(date(2026, 8, 31), state_dir=tmp_path)
    assert reloaded is not None
    assert reloaded.iv_base_ce == 15.0 and reloaded.regime == "B"


def test_a_later_process_does_not_overwrite_the_baseline(tmp_path: Path) -> None:
    """the strategy spec: captured once, LOCKED.

    The 10:15 scan is a separate process. If it re-captured, iv_now would equal
    iv_base and D1 would read ~0 for the rest of the day.
    """
    early = SimClock(ist_at(2026, 8, 31, 9, 16))
    capture_once(
        SessionBaselines(
            trade_date=date(2026, 8, 31),
            underlying="NIFTY",
            captured_at=early.now(),
            iv_base_ce=15.0,
            regime="B",
        ),
        clock=early,
        state_dir=tmp_path,
    )

    later = SimClock(ist_at(2026, 8, 31, 10, 15))
    got = capture_once(
        SessionBaselines(
            trade_date=date(2026, 8, 31),
            underlying="NIFTY",
            captured_at=later.now(),
            iv_base_ce=99.9,
            regime="A",
        ),
        clock=later,
        state_dir=tmp_path,
    )
    assert got.iv_base_ce == 15.0 and got.regime == "B"


def test_base_late_is_set_after_0930(tmp_path: Path) -> None:
    """PLAN.md: "base_late flag set when baseline captured after 09:30"."""
    for hhmm, want in (((9, 16), False), ((9, 45), True)):
        clock = SimClock(ist_at(2026, 9, 1 + int(want), *hhmm))
        got = capture_once(
            SessionBaselines(trade_date=clock.today(), underlying="NIFTY", captured_at=clock.now()),
            clock=clock,
            state_dir=tmp_path,
        )
        assert got.base_late is want


def test_missing_baselines_return_none_not_empty(tmp_path: Path) -> None:
    assert load(date(2030, 1, 1), state_dir=tmp_path) is None


def test_corrupt_baseline_file_refuses_loudly(tmp_path: Path) -> None:
    (tmp_path / "session_20260831.json").write_text("{ not json")
    with pytest.raises(DataError, match="baseline"):
        load(date(2026, 8, 31), state_dir=tmp_path)


# --- FeatureEngine --------------------------------------------------------


def test_engine_names_what_it_could_not_compute() -> None:
    """ARCHITECTURE.md section 4: degraded inputs are NAMED, never silent."""
    engine = FeatureEngine(
        (
            FeatureSpec("pcr", lambda i: i["ce"] and 1.0, requires=frozenset({"ce"})),
            FeatureSpec(
                "oi_conc",
                lambda i: i["nbrs"],
                requires=frozenset({"nbrs"}),
                degrades="D7 thin-chain guard unavailable",
            ),
        )
    )
    frame = engine.compute({"ce": 1})
    assert frame.has("pcr")
    assert frame.degraded_inputs == ("oi_conc",)
    assert "missing inputs" in frame.unavailable["oi_conc"]


def test_reading_an_unavailable_feature_raises_rather_than_returning_none() -> None:
    """A silent None could be mistaken for a measured zero."""
    engine = FeatureEngine((FeatureSpec("x", lambda i: None),))
    frame = engine.compute({})
    with pytest.raises(DataError, match="unavailable"):
        frame["x"]
    assert frame.get("x") is None


def test_a_not_implemented_feature_is_unavailable_not_a_crash() -> None:
    """body_ratio must degrade the card, not take the process down."""
    engine = FeatureEngine((FeatureSpec("body_ratio", lambda i: C.body_ratio(bar(1))),))
    frame = engine.compute({})
    assert "body_ratio" in frame.unavailable
    assert "body_ratio is undefined" in frame.unavailable["body_ratio"]


def test_a_real_defect_still_propagates() -> None:
    """GUARDRAILS.md section 2 rule 6: an unhandled error must not be swallowed."""
    engine = FeatureEngine((FeatureSpec("boom", lambda i: 1 / 0),))
    with pytest.raises(ZeroDivisionError):
        engine.compute({})


def test_duplicate_specs_are_refused() -> None:
    with pytest.raises(DataError, match="duplicate"):
        FeatureEngine((FeatureSpec("x", lambda i: 1), FeatureSpec("x", lambda i: 2)))
