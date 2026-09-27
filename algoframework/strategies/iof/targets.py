"""Targets & stops engine -- verbatim port of `iof_v2`'s `iof/engine/targets.py`."""

from __future__ import annotations

import math
from datetime import time as _time
from typing import Any

from . import feat as F
from .models import Candle


def _tp(s: str) -> _time:
    h, m = s.split(":")
    return _time(int(h), int(m))


def compute(
    entry: float,
    straddle: float,
    intraday_gain_pct: float,
    t: _time,
    leg_candles: tuple[Candle, ...],
    dte: int,
    lot_size: int,
    d11: int,
    spot: float,
    y_high: float,
    y_low: float,
    side: str,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    tc = cfg["targets"]
    if (
        t < _tp(tc["straddle"]["before"])
        and entry < tc["straddle"]["entry_max"]
        and intraday_gain_pct < tc["straddle"]["gain_max_pct"]
        and straddle > 0
    ):
        f = tc["straddle"]["fracs"]
        t1, t2, t3 = (
            entry + straddle * f[0],
            entry + straddle * f[1],
            entry + straddle * f[2],
        )
        method = "STRADDLE"
    else:
        cl = F.closed(leg_candles)[-tc["candle"]["n_closed"] :]
        if len(cl) == tc["candle"]["n_closed"]:
            abr = sum(c.body_ratio for c in cl) / len(cl)
            if abr < tc["candle"]["body_thresh"]:
                base = (sum(c.body for c in cl) / len(cl)) * tc["candle"]["body_mult"]
                method = "CANDLE(body)"
            else:
                base = sum(c.rng for c in cl) / len(cl)
                method = "CANDLE"
            m = tc["candle"]["mults"]
            t1, t2, t3 = entry + base * m[0], entry + base * m[1], entry + base * m[2]
        else:
            t1 = t2 = t3 = entry
            method = "FLOOR"
    slf = tc["backup_sl"]["dte_ge3"] if dte >= 3 else tc["backup_sl"]["dte_le2"]
    sl = entry * slf
    r = entry - sl
    if t1 > tc["conservative_cap_mult"] * (entry + r):
        t1 = entry + r
    fl = tc["floors"]
    t1 = max(t1, entry + max(fl["t1"][0], entry * fl["t1"][1] / 100.0))
    t2 = max(t2, entry + max(fl["t2"][0], entry * fl["t2"][1] / 100.0))
    t3 = max(t3, entry + max(fl["t3"][0], entry * fl["t3"][1] / 100.0))
    t1 = max(t1, entry + math.ceil(tc["net_floor_rs"] / lot_size))
    eps = tc["ordering_eps"]
    t2 = max(t2, t1 + eps)
    t3 = max(t3, t2 + eps)
    if d11 == 2:
        spot_sl = y_high if side == "CE" else y_low
        basis = "y_extreme"
    else:
        spot_sl = (
            spot * (1 - tc["spot_sl_pct"] / 100.0)
            if side == "CE"
            else spot * (1 + tc["spot_sl_pct"] / 100.0)
        )
        basis = "pct"
    return {
        "method": method,
        "t1": round(t1, 2),
        "t2": round(t2, 2),
        "t3": round(t3, 2),
        "sl": round(sl, 2),
        "r": round(r, 2),
        "spot_sl": round(spot_sl, 2),
        "spot_sl_basis": basis,
        "booking": {
            "t1_frac": tc["booking"]["t1_frac"],
            "t2_frac": tc["booking"]["t2_frac"],
            "eod": tc["booking"]["eod"],
        },
    }
