"""F-122 input gaps and the F-123 confirmation score (monitor-only, shadow)."""

from __future__ import annotations

import sys
from dataclasses import replace
from datetime import date, datetime
from datetime import time as dtime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from monitor import scoring  # noqa: E402
from monitor.dhan import IST  # noqa: E402
from monitor.models import DayBaseline, Leg, MarketView  # noqa: E402
from monitor.scoring import Dim, SideResult, confirmation_score, input_gaps  # noqa: E402


def _side(name: str, adj: int, **scores: int) -> SideResult:
    every = {**{f"d{i}": 0 for i in range(1, 13)}, **scores}
    dims = {k: Dim(score=s, note="") for k, s in every.items()}
    r = SideResult(side=name, leg=Leg(ltp=100.0), dims=dims, iv_chg=0.0, vol_velocity=0.0,
                   move_pct=0.0, dirmove=0.0, broke_high=False, broke_low=False, at1=False)
    r.raw = adj
    return r


def test_cs_counts_each_flag() -> None:
    chosen = _side("CE", 18, d9=1, d10=2, d7=0)
    other = _side("PE", 9, d7=1)
    cs, flags = confirmation_score(chosen, other, at2=False, now=dtime(12, 0))
    assert cs == 8 and len(flags) == 8
    cs, flags = confirmation_score(chosen, other, at2=True, now=dtime(10, 30))
    assert cs == 6 and "no_at2" not in flags and "not_1000_1130" not in flags


def test_cs_morning_window_is_half_open() -> None:
    a, b = _side("CE", 0), _side("PE", 0)
    assert "not_1000_1130" not in confirmation_score(a, b, False, dtime(10, 0))[1]
    assert "not_1000_1130" in confirmation_score(a, b, False, dtime(11, 30))[1]
    assert "not_1000_1130" in confirmation_score(a, b, False, dtime(9, 59))[1]


def test_cs_spread_flag_uses_adj_difference() -> None:
    assert "spread_le10" in confirmation_score(_side("CE", 20), _side("PE", 10), False, dtime(12, 0))[1]
    assert "spread_le10" not in confirmation_score(_side("CE", 21), _side("PE", 10), False, dtime(12, 0))[1]


def _view(ce: Leg, pe: Leg, vix: float = 14.0, base: DayBaseline | None = None) -> MarketView:
    b = base or DayBaseline(trade_date=date(2026, 11, 11), captured_at=datetime(2026, 11, 11, 9, 15, tzinfo=IST),
                            iv_base_ce=12.0, iv_base_pe=13.0, vix_base=14.0, vix_prev=14.5, hv30=12.0,
                            y_high=24100.0, y_low=23900.0, y_close=24000.0, regime="B", base_late=False)
    return MarketView(index="NIFTY", now=datetime(2026, 11, 11, 11, 0, tzinfo=IST), spot=24010.0,
                      chain={24000.0: {"CE": ce, "PE": pe}}, atm=24000.0, step=50.0, dte=5, vix=vix,
                      baseline=b, index_bars=(), leg_bars={}, expiry=date(2026, 11, 17))


GOOD = Leg(ltp=120.0, prev_close=110.0, oi=1e6, oi_prev=9e5, iv=12.5, delta=0.5)


def test_no_gaps_on_a_complete_view() -> None:
    assert input_gaps(_view(GOOD, GOOD)) == []


def test_missing_or_zero_iv_is_a_gap_the_11_nov_case() -> None:
    gone = Leg(ltp=120.0, prev_close=110.0, oi=1e6, oi_prev=9e5, iv=0.0, delta=0.5, missing=("iv",))
    zero = Leg(ltp=120.0, prev_close=110.0, oi=1e6, oi_prev=9e5, iv=0.0, delta=0.5)
    assert input_gaps(_view(GOOD, gone)) == ["pe_iv"]
    assert input_gaps(_view(zero, GOOD)) == ["ce_iv"]
    # and the scorer itself still treats it exactly as the engine does (parity):
    card = scoring.evaluate(_view(GOOD, zero), scoring_cfg())
    assert card["sides"], card["reasons"]
    assert "d1_iv_crush" in card["sides"]["PE"].vetoes


def test_missing_vix_and_baseline_are_gaps() -> None:
    assert input_gaps(_view(GOOD, GOOD, vix=0.0)) == ["vix"]
    v = _view(GOOD, GOOD)
    assert input_gaps(replace(v, baseline=None)) == ["baseline"]
    assert input_gaps(replace(v, baseline=replace(v.baseline, iv_base_pe=None))) == ["iv_base_pe"]


def scoring_cfg() -> dict:
    from monitor.config import Settings, load_params

    return load_params(Settings())
