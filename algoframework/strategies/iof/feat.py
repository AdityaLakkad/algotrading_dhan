"""Chain / candle feature derivations -- verbatim port of `iof_v2`'s
`iof/data/features.py`. Pure.
"""

from __future__ import annotations

import math
from itertools import pairwise

from .models import Candle, ChainRow, num_or_zero


def closed(candles: tuple[Candle, ...]) -> tuple[Candle, ...]:
    """Forming candle ALWAYS dropped. len 0/1 -> ()."""
    if not candles or len(candles) < 2:
        return ()
    return candles[:-1]


def pcr(chain: tuple[ChainRow, ...]) -> float:
    ce = sum(r.ce.oi for r in chain if r.ce)
    pe = sum(r.pe.oi for r in chain if r.pe)
    if ce <= 0:
        return 1.0 if pe <= 0 else 9.99
    return pe / ce


def max_pain(chain: tuple[ChainRow, ...]) -> float:
    strikes = [r.strike for r in chain]
    if not strikes:
        return 0.0
    best_k, best_pay = 0.0, None
    for k in strikes:
        pay = 0.0
        for r in chain:
            s = r.strike
            if r.ce and k > s:
                pay += r.ce.oi * (k - s)
            if r.pe and k < s:
                pay += r.pe.oi * (s - k)
        if best_pay is None or pay < best_pay:
            best_pay, best_k = pay, k
    return best_k


def hv30(daily_closes_ending_yesterday: tuple[float, ...]) -> float:
    closes = list(daily_closes_ending_yesterday[-31:])
    if len(closes) < 15:
        return 0.0
    rets = [math.log(b / a) for a, b in pairwise(closes) if a > 0 and b > 0]
    if len(rets) < 2:
        return 0.0
    mu = sum(rets) / len(rets)
    var = sum((r - mu) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(var) * math.sqrt(252) * 100.0


def vol_velocity(candles: tuple[Candle, ...], n: int = 5) -> float:
    cl = closed(candles)
    if len(cl) < n + 1:
        return 0.0
    last = cl[-1].volume
    prior = cl[-(n + 1) : -1]
    m = sum(c.volume for c in prior) / n
    if m <= 0:
        return 0.0
    return last / m


def spot_move_pct(spot: float, y_close: float) -> float:
    if y_close <= 0:
        return 0.0
    return (spot - y_close) / y_close * 100.0


def oi_concentration(chain: tuple[ChainRow, ...], strike: float, side: str, step: float) -> float:
    def oi_at(k: float) -> float | None:
        for r in chain:
            if r.strike == k:
                q = r.ce if side == "CE" else r.pe
                return q.oi if q else None
        return None

    own = num_or_zero(oi_at(strike))
    neigh = []
    for d in (-2, -1, 1, 2):
        v = oi_at(strike + d * step)
        if v is not None and v > 0:
            neigh.append(v)
    if len(neigh) < 2:
        return 1.0
    avg = sum(neigh) / len(neigh)
    if avg <= 0:
        return 1.0
    return own / avg
