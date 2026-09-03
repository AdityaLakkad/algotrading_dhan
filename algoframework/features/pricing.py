"""Black-Scholes: IV solve (Brent) and greeks.

PLAN.md Phase 2 task 3; ARCHITECTURE.md section 2.

**The model is Black-Scholes.** Specified in `CLAUDE.md`, `ARCHITECTURE.md`
(section 2 and 3.1) and `PLAN.md` (SCOPE, Phase 2 build, Phase 2 acceptance).
Not a choice available here -- see docs/FINDINGS.md F-095.

**Every input comes from `PricingConfig`, which has no defaults.** The risk-free
rate, dividend yield, day count, expiry instant and IV price basis are stated in
no project document (F-013). This module therefore cannot be called without an
explicit operator ruling, and `require_pricing()` refuses with a message saying
so. That is deliberate: GUARDRAILS.md section 0 -- a wrong number is worse than
no number, and an assumed `r` would silently shift D1, D6, D10 and AT7.

**Refusal, never clamping.** A solve that wants sigma outside the configured
bracket is reporting bad input, so it returns `None` and the caller propagates a
refusal. Clamping to the bracket edge would manufacture a plausible IV from an
implausible price -- the precise failure the prime directive names.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from algoframework.core.clock import IST
from algoframework.core.config import PricingConfig
from algoframework.core.errors import DataError

_SQRT_2PI = math.sqrt(2.0 * math.pi)

#: Trading days per year, for the trading_252 day count.
TRADING_DAYS = 252.0
CALENDAR_DAYS = 365.0


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / _SQRT_2PI


@dataclass(frozen=True, slots=True)
class Greeks:
    """Computed greeks. Distinct type from `BrokerGreeks` on purpose.

    Two types rather than one so that "did this come from us or from Dhan"
    is answerable by looking at the object, not by tracing where it was built.
    `BrokerGreeks` is a cross-check (PLAN.md Phase 2: "sanity, not authority").
    """

    delta: float
    gamma: float
    theta: float
    vega: float


def year_fraction(now: datetime, expiry: date, config: PricingConfig) -> float:
    """Time to expiry in years, under the configured day count.

    The expiry *instant* is configured because the documents disagree: the
    market closes 15:30 IST, but the Dhan scrip master stamps expiry rows
    14:30 (F-073). On DTE 0 that hour is a large fraction of remaining life.

    Returns 0.0 at or past expiry. Callers must treat 0.0 as "no time value
    left" and refuse to solve, rather than dividing by it.
    """
    hh, mm = (int(part) for part in config.expiry_time_ist.split(":"))
    expiry_at = datetime.combine(expiry, time(hh, mm), tzinfo=IST)
    if now.tzinfo is None:
        raise DataError("naive datetime in year_fraction", reason="pricing_naive_ts")

    remaining = expiry_at - now.astimezone(IST)
    if remaining <= timedelta(0):
        return 0.0

    days = remaining.total_seconds() / 86400.0
    if config.day_count == "calendar_365":
        return days / CALENDAR_DAYS
    if config.day_count == "calendar_252":
        return days / TRADING_DAYS
    # trading_252: count only weekdays, keeping the intraday fraction.
    whole = int(days)
    cursor = now.astimezone(IST).date()
    trading = 0
    for _ in range(whole):
        cursor += timedelta(days=1)
        if cursor.weekday() < 5:
            trading += 1
    # NOTE: `session.holidays` is empty (PLAN.md open item 3), so exchange
    # holidays are NOT excluded here. Recorded rather than silently ignored.
    return (trading + (days - whole)) / TRADING_DAYS


def bs_price(
    spot: float, strike: float, t: float, sigma: float, config: PricingConfig, *, is_call: bool
) -> float:
    """Black-Scholes-Merton price with continuous dividend yield."""
    if t <= 0.0 or sigma <= 0.0:
        intrinsic = (spot - strike) if is_call else (strike - spot)
        return max(0.0, intrinsic)

    r, q = config.risk_free_rate, config.dividend_yield
    vol = sigma * math.sqrt(t)
    d1 = (math.log(spot / strike) + (r - q + 0.5 * sigma * sigma) * t) / vol
    d2 = d1 - vol
    disc_q = math.exp(-q * t)
    disc_r = math.exp(-r * t)

    if is_call:
        return spot * disc_q * _norm_cdf(d1) - strike * disc_r * _norm_cdf(d2)
    return strike * disc_r * _norm_cdf(-d2) - spot * disc_q * _norm_cdf(-d1)


def compute_greeks(
    spot: float, strike: float, t: float, sigma: float, config: PricingConfig, *, is_call: bool
) -> Greeks | None:
    """Delta, gamma, theta, vega. ``None`` when they are undefined.

    Undefined means expired or zero vol -- there is no gamma on a contract with
    no time left. Returning None rather than 0.0 keeps "undefined" distinct from
    "measured as zero" (GUARDRAILS.md I4).

    Units follow market convention, which is not the raw partial derivative:
    **vega per 1 IV point** (1% move) and **theta per calendar day**. Stated
    because a vega that is 100x off looks plausible and would misprice D10.
    """
    if t <= 0.0 or sigma <= 0.0 or spot <= 0.0 or strike <= 0.0:
        return None

    r, q = config.risk_free_rate, config.dividend_yield
    vol = sigma * math.sqrt(t)
    d1 = (math.log(spot / strike) + (r - q + 0.5 * sigma * sigma) * t) / vol
    d2 = d1 - vol
    disc_q = math.exp(-q * t)
    disc_r = math.exp(-r * t)
    pdf = _norm_pdf(d1)

    delta = disc_q * (_norm_cdf(d1) if is_call else _norm_cdf(d1) - 1.0)
    gamma = disc_q * pdf / (spot * vol)
    vega = spot * disc_q * pdf * math.sqrt(t) / 100.0

    common = -spot * disc_q * pdf * sigma / (2.0 * math.sqrt(t))
    if is_call:
        theta = common - r * strike * disc_r * _norm_cdf(d2) + q * spot * disc_q * _norm_cdf(d1)
    else:
        theta = common + r * strike * disc_r * _norm_cdf(-d2) - q * spot * disc_q * _norm_cdf(-d1)
    theta /= CALENDAR_DAYS

    return Greeks(delta=delta, gamma=gamma, theta=theta, vega=vega)


def implied_volatility(
    price: float,
    spot: float,
    strike: float,
    t: float,
    config: PricingConfig,
    *,
    is_call: bool,
) -> float | None:
    """Solve for sigma by Brent's method. ``None`` when no solution exists.

    ARCHITECTURE.md section 2 specifies Brent. It is used rather than
    Newton-Raphson because Newton is not guaranteed to converge for deep
    out-of-the-money options where vega approaches zero -- exactly the strikes
    a thin chain is full of. Brent is bracketed, so it either converges or
    reports that the price lies outside the bracket.

    Returns None (never a clamped edge value) when:
      * time or price is non-positive;
      * the price is below intrinsic -- arbitrage, so the quote is broken;
      * the price implies vol outside the configured bracket.

    Every one of those is a refusal the caller must propagate.
    """
    if t <= 0.0 or price <= 0.0 or spot <= 0.0 or strike <= 0.0:
        return None

    intrinsic = max(0.0, (spot - strike) if is_call else (strike - spot))
    if price < intrinsic - 1e-9:
        # Below intrinsic value: not a solvable option price.
        return None

    lo, hi = config.iv_solver_min, config.iv_solver_max
    tol = config.iv_solver_tolerance

    def f(sigma: float) -> float:
        return bs_price(spot, strike, t, sigma, config, is_call=is_call) - price

    f_lo, f_hi = f(lo), f(hi)
    if f_lo * f_hi > 0.0:
        # The price is not attainable anywhere in the bracket. Refuse.
        return None

    a, b, fa, fb = lo, hi, f_lo, f_hi
    if abs(fa) < abs(fb):
        a, b, fa, fb = b, a, fb, fa
    c, fc = a, fa
    d = 0.0
    bisect_last = True

    for _ in range(200):
        if abs(b - a) < tol or fb == 0.0:
            break
        if fa != fc and fb != fc:
            s = (
                a * fb * fc / ((fa - fb) * (fa - fc))
                + b * fa * fc / ((fb - fa) * (fb - fc))
                + c * fa * fb / ((fc - fa) * (fc - fb))
            )
        elif fb != fa:
            s = b - fb * (b - a) / (fb - fa)
        else:
            s = (a + b) / 2.0

        lower, upper = sorted(((3.0 * a + b) / 4.0, b))
        use_bisection = (
            not (lower < s < upper)
            or (bisect_last and abs(s - b) >= abs(b - c) / 2.0)
            or (not bisect_last and abs(s - b) >= abs(c - d) / 2.0)
        )
        if use_bisection:
            s = (a + b) / 2.0
            bisect_last = True
        else:
            bisect_last = False

        fs = f(s)
        d, c, fc = c, b, fb
        if fa * fs < 0.0:
            b, fb = s, fs
        else:
            a, fa = s, fs
        if abs(fa) < abs(fb):
            a, b, fa, fb = b, a, fb, fa

    return b


@dataclass(frozen=True, slots=True)
class PricedLeg:
    """IV and greeks for one leg, plus the broker's own values for cross-check."""

    iv: float | None
    greeks: Greeks | None
    #: PLAN.md Phase 2 task 7: log iv_broker alongside computed IV, alert on
    #: divergence. Carried here so the cross-check has both numbers in one place.
    iv_broker: float | None

    @property
    def iv_divergence(self) -> float | None:
        """Computed IV minus the broker's, in IV points. None if either absent.

        A cross-check, not a correction. PLAN.md: "sanity, not authority"
        (and F-097: Dhan's greeks match no reproducible convention).
        """
        if self.iv is None or self.iv_broker is None:
            return None
        return self.iv * 100.0 - self.iv_broker
