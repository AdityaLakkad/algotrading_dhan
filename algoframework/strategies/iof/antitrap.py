"""Anti-traps AT1-AT7 -- verbatim port of `iof_v2`'s `iof/engine/antitrap.py`.
Restrictive only; NEVER add score, NEVER promote.
"""

from __future__ import annotations

from typing import Any

from . import feat as F
from .models import Candle, OptionQuote


def at1_label_lied(q: OptionQuote, d2_score: int) -> tuple[int, bool]:
    """ltp_change_pct < 0 AND d2 >= 3 -> cap d2 at 2 and fire."""
    if q.ltp_change_pct < 0 and d2_score >= 3:
        return min(d2_score, 2), True
    return d2_score, False


def at2_no_candle_confirm(d9: int) -> bool:
    return d9 < 1


def at3_mean_reversion(move_pct: float, d11: int, cfg: dict[str, Any]) -> bool:
    return bool(abs(move_pct) <= cfg["antitrap"]["at3_move_pct"] and d11 == 0)


def at4_wait_no_follow_through(d1: int, dirmove_pct: float, cfg: dict[str, Any]) -> bool:
    a = cfg["antitrap"]
    return bool(d1 >= a["at4_d1_min"] and abs(dirmove_pct) < a["at4_dirmove_pct"])


def at6_kinetic_fail(
    vol_velocity: float, ltp_chg: float, d11: int, d2: int, cfg: dict[str, Any]
) -> bool:
    a = cfg["antitrap"]
    ok = (
        vol_velocity >= a["at6_vv_min"]
        and ltp_chg > 0
        and d11 >= a["at6_d11_min"]
        and d2 >= a["at6_d2_min"]
    )
    return not ok


def at5_trigger(side: str, y_high: float, y_low: float, cfg: dict[str, Any]) -> str:
    lvl = y_high if side == "CE" else y_low
    d = "beyond y_high" if side == "CE" else "beyond y_low"
    return (
        f"5m close {d} ({lvl:.1f}) with vol_velocity >= "
        f"{cfg['antitrap']['at5_vv_min']} -- must FIRE before any entry"
    )


def at7_premium_dislocation(
    opt_candles: tuple[Candle, ...],
    idx_candles: tuple[Candle, ...],
    delta: float,
    cfg: dict[str, Any],
) -> tuple[bool, float | None]:
    """Actual premium change over aligned CLOSED 5m grids MINUS the
    delta-implied change, as % of premium. FIRES when <= fire_pct.
    """
    oc, ic = F.closed(opt_candles), F.closed(idx_candles)
    if len(oc) < 2 or len(ic) < 2:
        return False, None
    if oc[-1].ts is not None and ic[-1].ts is not None:
        idx_by_ts = {c.ts: c for c in ic}
        o0, o1 = oc[-2], oc[-1]
        i0, i1 = idx_by_ts.get(o0.ts), idx_by_ts.get(o1.ts)
        if i0 is None or i1 is None:
            return False, None
    else:
        o0, o1 = oc[-2], oc[-1]
        i0, i1 = ic[-2], ic[-1]
    if o0.c <= 0:
        return False, None
    actual = o1.c - o0.c
    implied = delta * (i1.c - i0.c)
    dislocation_pct = (actual - implied) / o0.c * 100.0
    fired = dislocation_pct <= cfg["antitrap"]["at7"]["dislocation_fire_pct"]
    return fired, round(dislocation_pct, 2)
