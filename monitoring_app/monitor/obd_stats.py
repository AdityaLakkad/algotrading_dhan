"""OBD statistics (task spec s.7a) -- everything in PREMIUM POINTS per unit, so it
scales with lots; rupees = points x lot_size x lots.

The formulas are the operator's reference `obd_stats.py`
(`tests/reference/obd_stats.py.txt`), ported with the same names and
arithmetic; the module constants became arguments so measured cost and
slippage can replace the assumed ones (s.7a rule 3). `stats_block` assembles
the s.7a table from a book's closed trades. Pure.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from math import floor, log, sqrt
from statistics import mean, stdev
from typing import Any


def cost_pts(lots: int, lot: int, flat_rs: float = 40.0, prop_pts: float = 0.80) -> float:
    """Reference model: proportional part + flat brokerage over the units."""
    return prop_pts + flat_rs / (lot * lots)


def expectancy(p: float, t: float, s: float, slip: float, c: float, q: float | None = None,
               time_pts: float = 0.0) -> float:
    """E = p*T - q*(S+slip) + r*time_pts - c."""
    q = 1 - p if q is None else q
    return p * t - q * (s + slip) + (1 - p - q) * time_pts - c


def breakeven_p(t: float, s: float, slip: float, c: float) -> float:
    """p* = (S + slip + c) / (T + S + slip)."""
    return (s + slip + c) / (t + s + slip)


def trade_sd(p: float, t: float, s: float, slip: float) -> float:
    return (t + s + slip) * sqrt(p * (1 - p))


def wilson(wins: int, n: int, z: float = 1.645) -> tuple[float, float]:
    """90% interval for the true win rate."""
    ph = wins / n
    d = 1 + z * z / n
    mid = (ph + z * z / (2 * n)) / d
    half = z * sqrt(ph * (1 - ph) / n + z * z / (4 * n * n)) / d
    return mid - half, mid + half


def trades_needed(p_true: float, p0: float, za: float = 1.645, zb: float = 0.84) -> float:
    return ((za * sqrt(p0 * (1 - p0)) + zb * sqrt(p_true * (1 - p_true))) / (p_true - p0)) ** 2


def kelly(p: float, t: float, s: float, slip: float, c: float) -> float:
    b = (t - c) / (s + slip + c)
    return max(0.0, p - (1 - p) / b)


def sprt(p0: float, p1: float, alpha: float = 0.05, beta: float = 0.20) -> tuple[float, float, float, float]:
    """(+w per win, l per loss, accept bound, stop bound)."""
    w, lo = log(p1 / p0), -log((1 - p1) / (1 - p0))
    return w, lo, log((1 - beta) / alpha), log(beta / (1 - alpha))


def sprt_constants(p: Mapping[str, Any]) -> tuple[float, float, float, float]:
    """The sequential score of s.7a from the stated (not yet measured) cost and slippage."""
    pstar = breakeven_p(p["target_points"], p["stop_points"], p["assumed_stop_slip_pts"], p["assumed_cost_pts"])
    return sprt(pstar, p["sprt_p1"])


def stats_block(trades: Sequence[Mapping[str, Any]], p: Mapping[str, Any], lot_size: int,
                seq_score: float) -> dict[str, Any]:
    """s.7a for one book on one stamp. `trades` = closed rows with numeric
    `net_pts`, `cost_pts`, `exit_reason`, `stop_slippage_pts`. RECOVERED_* and
    UNRESOLVED rows must already be excluded. n = 0 -> every figure None."""
    t, s = p["target_points"], p["stop_points"]
    n = len(trades)
    out: dict[str, Any] = {"n": n}
    if n == 0:
        return out
    nets = [float(r["net_pts"]) for r in trades]
    wins = sum(1 for x in nets if x > 0)
    stops = sum(1 for r in trades if r["exit_reason"] == "SL")
    pr, qr = wins / n, stops / n
    measured = n >= 20  # s.7a rule 3
    slips = [float(r["stop_slippage_pts"]) for r in trades if r["exit_reason"] == "SL"]
    c = mean(float(r["cost_pts"]) for r in trades) if measured else p["assumed_cost_pts"]
    # Slippage is measured only on SL exits: until one has happened it stays the stated assumption.
    slip_measured = measured and bool(slips)
    slip = mean(slips) if slip_measured else p["assumed_stop_slip_pts"]
    pstar = breakeven_p(t, s, slip, c)
    e = expectancy(pr, t, s, slip, c, q=qr)
    sd = trade_sd(pr, t, s, slip)
    lo, hi = wilson(wins, n)
    k_lo = kelly(lo, t, s, slip, c)
    risk_per_lot = (s + slip + c) * lot_size
    risk_frac = min(k_lo / 4, p["max_risk_frac"])
    out.update(
        win_rate=round(pr, 3), stop_rate=round(qr, 3),
        cost_pts=round(c, 3), stop_slip_pts=round(slip, 3), cost_basis="measured" if measured else "assumed",
        slip_basis="measured" if slip_measured else "assumed",
        breakeven_p=round(pstar, 4), expectancy_pts=round(e, 3), trade_sd_pts=round(sd, 3),
        t_stat=round(e * sqrt(n) / sd, 2) if sd > 0 else None,
        mean_net_pts=round(mean(nets), 3), sd_net_pts=round(stdev(nets), 3) if n > 1 else None,
        wilson90=(round(lo, 4), round(hi, 4)),
        trades_still_needed=None if pr <= pstar else max(0, round(trades_needed(pr, pstar) - n)),
        seq_score=round(seq_score, 3), kelly_at_lower=round(k_lo, 4),
        max_lots=None if k_lo <= 0 else floor(p["capital_rupees"] * risk_frac / risk_per_lot),
        risk_per_lot_rupees=round(risk_per_lot, 2),
        size_may_rise=lo > pstar,  # s.7a rule 1
    )
    return out
