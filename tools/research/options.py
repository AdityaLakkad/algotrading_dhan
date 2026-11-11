"""Option premium model for research: Black-Scholes, r = q = 0, sigma = k * VIX.

Calibrated against the monitor's logged real premia (calibrate.py). It is an
approximation -- results built on it are re-checked on real option bars when
Dhan's /charts/rollingoption endpoint works again (FINDINGS).
"""
from __future__ import annotations

import math

SQ2 = math.sqrt(2.0)
MIN_PER_YEAR = 365.0 * 24 * 60


def ncdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / SQ2))


def bs(spot: float, strike: float, t_years: float, sigma: float, call: bool) -> float:
    intrinsic = max(spot - strike, 0.0) if call else max(strike - spot, 0.0)
    if t_years <= 0 or sigma <= 0:
        return intrinsic
    v = sigma * math.sqrt(t_years)
    d1 = (math.log(spot / strike) + 0.5 * v * v) / v
    d2 = d1 - v
    if call:
        return spot * ncdf(d1) - strike * ncdf(d2)
    return strike * ncdf(-d2) - spot * ncdf(-d1)


def minutes_to_expiry(now_min_of_day: int, days_to_expiry_cal: int) -> float:
    """Calendar minutes from now to 15:30 on the expiry day. now_min_of_day = minutes since 00:00."""
    return days_to_expiry_cal * 1440 + (15 * 60 + 30) - now_min_of_day


# sigma multiplier on VIX by calendar days to expiry (set by calibrate.py; defaults = 1.0)
K_BY_DTE: dict[int, float] = {}


def sigma_for(vix: float, dte: int) -> float:
    k = K_BY_DTE.get(min(dte, 6), K_BY_DTE.get(6, 1.0)) if K_BY_DTE else 1.0
    return k * vix / 100.0


def premium(spot: float, strike: float, call: bool, vix: float, dte: int, min_of_day: int) -> float:
    t = max(minutes_to_expiry(min_of_day, dte), 1.0) / MIN_PER_YEAR
    return bs(spot, strike, t, sigma_for(vix, dte), call)


def costs(entry: float, exit_: float, qty: int, slip: float) -> float:
    """Round-trip cost in Rs for a long option (Dhan / NSE, 2025-26 schedule) incl. slippage per side."""
    brok = 40.0
    stt = 0.001 * exit_ * qty
    txn = 0.0003503 * (entry + exit_) * qty
    sebi = 1e-6 * (entry + exit_) * qty
    stamp = 0.00003 * entry * qty
    gst = 0.18 * (brok + txn + sebi)
    return brok + stt + txn + sebi + stamp + gst + 2 * slip * qty
