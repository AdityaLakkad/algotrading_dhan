"""Regime classification -- verbatim port of `iof_v2`'s `iof/engine/regime.py`.
C first (crush is a veto). Locked per session; panic override only above VIX 20.
"""

from __future__ import annotations

from typing import Any


def vix_chg_pct(vix: float, vix_prev: float) -> float:
    if vix_prev <= 0:
        return 0.0
    return (vix - vix_prev) / vix_prev * 100.0


def classify(
    avg_atm_iv_chg_pct: float,
    vix: float,
    vix_prev: float,
    spot_broke_y_range: bool,
    cfg: dict[str, Any],
) -> str:
    rc = cfg["regime"]
    vchg = vix_chg_pct(vix, vix_prev)
    if avg_atm_iv_chg_pct <= rc["crush_iv_chg_pct"] or vchg <= rc["crush_vix_chg_pct"]:
        return "C"
    a_ok = vix > rc["expand_vix_min"]
    if rc.get("expand_require_vix_rising", True):
        a_ok = a_ok and vchg > 0
    if rc.get("expand_require_range_break", True):
        a_ok = a_ok and spot_broke_y_range
    if a_ok:
        return "A"
    return "B"
