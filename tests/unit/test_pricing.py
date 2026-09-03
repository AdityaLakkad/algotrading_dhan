"""Black-Scholes: IV solve and greeks. PLAN.md Phase 2 acceptance."""

from __future__ import annotations

import json
import math
from datetime import date
from pathlib import Path

import pytest

from algoframework.core.clock import ist_at
from algoframework.core.config import PricingConfig
from algoframework.core.errors import DataError
from algoframework.data.normalize import normalize_chain
from algoframework.features.pricing import (
    PricedLeg,
    bs_price,
    compute_greeks,
    implied_volatility,
    year_fraction,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "dhan"
NOW = ist_at(2026, 8, 27, 12, 5)
EXPIRY = date(2026, 9, 1)


@pytest.fixture(scope="module")
def cfg() -> PricingConfig:
    """A TEST config. Not a recommendation -- F-013 is the operator's ruling."""
    return PricingConfig(
        risk_free_rate=0.07,
        dividend_yield=0.0,
        day_count="calendar_365",
        expiry_time_ist="15:30",
        iv_price_basis="mid",
        iv_solver_min=1e-4,
        iv_solver_max=5.0,
        iv_solver_tolerance=1e-8,
    )


@pytest.fixture(scope="module")
def chain():  # type: ignore[no-untyped-def]
    return normalize_chain(
        json.loads((FIXTURES / "chain_nifty_20260901.json").read_text()),
        underlying="NIFTY",
        expiry=EXPIRY,
        ts_receive=NOW,
    )


# --- acceptance: BSM round trip ------------------------------------------


def test_round_trip_recovers_the_input_price(cfg: PricingConfig, chain) -> None:  # type: ignore[no-untyped-def]
    """PLAN.md Phase 2: "price -> IV -> price recovers input to < 0.01"."""
    t = year_fraction(NOW, EXPIRY, cfg)
    checked, worst = 0, 0.0
    for (strike, opt), quote in chain.quotes.items():
        if abs(strike - chain.spot) > 500 or quote.bid is None or quote.ask is None:
            continue
        price = quote.mid
        iv = implied_volatility(price, chain.spot, strike, t, cfg, is_call=opt == "CE")
        if iv is None:
            continue
        recovered = bs_price(chain.spot, strike, t, iv, cfg, is_call=opt == "CE")
        worst = max(worst, abs(recovered - price))
        checked += 1
    assert checked > 20, f"expected a real sample, got {checked}"
    assert worst < 0.01, f"worst recovery error {worst}"


def test_round_trip_is_exact_to_machine_precision(cfg: PricingConfig) -> None:
    """0.01 is the stated bar; Brent should do far better than that."""
    t = year_fraction(NOW, EXPIRY, cfg)
    price = bs_price(24150.0, 24150.0, t, 0.11, cfg, is_call=True)
    iv = implied_volatility(price, 24150.0, 24150.0, t, cfg, is_call=True)
    assert iv is not None
    assert iv == pytest.approx(0.11, abs=1e-6)


# --- refusal, never clamping ---------------------------------------------


@pytest.mark.parametrize(
    ("price", "spot", "strike", "t"),
    [
        (0.0, 24150.0, 24150.0, 0.01),  # no price
        (-5.0, 24150.0, 24150.0, 0.01),  # negative price
        (100.0, 24150.0, 24150.0, 0.0),  # expired
        (100.0, 24150.0, 24150.0, -0.5),  # past expiry
    ],
)
def test_unsolvable_inputs_return_none(
    cfg: PricingConfig, price: float, spot: float, strike: float, t: float
) -> None:
    assert implied_volatility(price, spot, strike, t, cfg, is_call=True) is None


def test_price_below_intrinsic_is_refused(cfg: PricingConfig) -> None:
    """Below intrinsic is arbitrage -- the quote is broken, not the vol."""
    t = year_fraction(NOW, EXPIRY, cfg)
    # 24000 call with spot 24500 has intrinsic 500; a price of 100 is impossible.
    assert implied_volatility(100.0, 24500.0, 24000.0, t, cfg, is_call=True) is None


def test_vol_outside_the_bracket_returns_none_not_the_edge(cfg: PricingConfig) -> None:
    """GUARDRAILS.md section 0: clamping would manufacture a plausible IV."""
    t = year_fraction(NOW, EXPIRY, cfg)
    # A price near the theoretical maximum implies vol far above the bracket.
    absurd = bs_price(24150.0, 24150.0, t, 4.999, cfg, is_call=True) * 1.5
    got = implied_volatility(absurd, 24150.0, 24150.0, t, cfg, is_call=True)
    assert got is None
    assert got != cfg.iv_solver_max


# --- greeks ---------------------------------------------------------------


def test_greeks_are_none_when_undefined(cfg: PricingConfig) -> None:
    """No gamma on a contract with no time left. None, not 0.0 (I4)."""
    assert compute_greeks(24150.0, 24150.0, 0.0, 0.11, cfg, is_call=True) is None
    assert compute_greeks(24150.0, 24150.0, 0.01, 0.0, cfg, is_call=True) is None


def test_call_and_put_delta_signs_and_parity(cfg: PricingConfig) -> None:
    t = year_fraction(NOW, EXPIRY, cfg)
    call = compute_greeks(24150.0, 24150.0, t, 0.11, cfg, is_call=True)
    put = compute_greeks(24150.0, 24150.0, t, 0.11, cfg, is_call=False)
    assert call is not None and put is not None
    assert 0.0 < call.delta < 1.0
    assert -1.0 < put.delta < 0.0
    # delta_call - delta_put = e^{-qT}; q is 0 here, so 1.0
    assert call.delta - put.delta == pytest.approx(math.exp(-cfg.dividend_yield * t), abs=1e-9)
    # gamma and vega are identical for call and put
    assert call.gamma == pytest.approx(put.gamma)
    assert call.vega == pytest.approx(put.vega)


def test_long_options_decay_and_gamma_peaks_at_the_money(cfg: PricingConfig) -> None:
    t = year_fraction(NOW, EXPIRY, cfg)
    atm = compute_greeks(24150.0, 24150.0, t, 0.11, cfg, is_call=True)
    otm = compute_greeks(24150.0, 25000.0, t, 0.11, cfg, is_call=True)
    assert atm is not None and otm is not None
    assert atm.theta < 0, "a long option must lose value with time"
    assert atm.gamma > otm.gamma, "gamma peaks at the money"
    assert atm.vega > otm.vega


def test_vega_and_theta_use_market_units(cfg: PricingConfig) -> None:
    """vega per 1 IV point, theta per calendar day.

    A vega 100x off looks entirely plausible and would misprice D10's vega leg.
    """
    t = year_fraction(NOW, EXPIRY, cfg)
    g = compute_greeks(24150.0, 24150.0, t, 0.11, cfg, is_call=True)
    assert g is not None
    # 1 IV point of vega should roughly equal the price change for +1% vol.
    p0 = bs_price(24150.0, 24150.0, t, 0.11, cfg, is_call=True)
    p1 = bs_price(24150.0, 24150.0, t, 0.12, cfg, is_call=True)
    assert g.vega == pytest.approx(p1 - p0, rel=0.02)
    # one day of theta should be small relative to the premium, not 365x it
    assert abs(g.theta) < p0


# --- time to expiry -------------------------------------------------------


def test_year_fraction_respects_the_configured_expiry_instant(cfg: PricingConfig) -> None:
    """F-073: the scrip master says 14:30, the market closes 15:30."""
    at_1530 = year_fraction(NOW, EXPIRY, cfg)
    cfg_1430 = cfg.model_copy(update={"expiry_time_ist": "14:30"})
    assert year_fraction(NOW, EXPIRY, cfg_1430) < at_1530
    # one hour, in years
    assert at_1530 - year_fraction(NOW, EXPIRY, cfg_1430) == pytest.approx(1 / 24 / 365, rel=1e-6)


def test_year_fraction_is_zero_at_and_after_expiry(cfg: PricingConfig) -> None:
    assert year_fraction(ist_at(2026, 9, 1, 15, 30), EXPIRY, cfg) == 0.0
    assert year_fraction(ist_at(2026, 9, 2, 9, 15), EXPIRY, cfg) == 0.0


def test_day_count_conventions_differ(cfg: PricingConfig) -> None:
    cal365 = year_fraction(NOW, EXPIRY, cfg)
    cal252 = year_fraction(NOW, EXPIRY, cfg.model_copy(update={"day_count": "calendar_252"}))
    assert cal252 > cal365  # same days, smaller denominator


def test_naive_now_is_refused(cfg: PricingConfig) -> None:
    from datetime import datetime

    with pytest.raises(DataError, match="naive"):
        year_fraction(datetime(2026, 8, 27, 12, 5), EXPIRY, cfg)


# --- the broker cross-check ----------------------------------------------


def test_iv_divergence_is_reported_not_corrected() -> None:
    """PLAN.md Phase 2 task 7. "Sanity, not authority" (and F-097)."""
    leg = PricedLeg(iv=0.1130, greeks=None, iv_broker=10.36)
    assert leg.iv_divergence == pytest.approx(11.30 - 10.36, abs=1e-9)
    assert PricedLeg(iv=None, greeks=None, iv_broker=10.36).iv_divergence is None
    assert PricedLeg(iv=0.11, greeks=None, iv_broker=None).iv_divergence is None
