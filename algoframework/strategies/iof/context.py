"""Context flags & phases -- verbatim port of `iof_v2`'s `iof/engine/context.py`.
Flags NEVER mutate scores; they feed shadow weights and the risk-flag counter.
"""

from __future__ import annotations

from datetime import time as _time
from typing import Any

from .models import Snapshot


def _tp(s: str) -> _time:
    h, m = s.split(":")
    return _time(int(h), int(m))


def flags(
    snap: Snapshot,
    regime: str,
    move_pct: float,
    vchg_pct: float,
    broke_y_range: bool,
    d11_threshold: float,
    raw_d3: int,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    cc = cfg["context"]
    t = snap.taken_at.time()
    if t < _tp(cc["opening_before"]):
        phase = "opening"
    elif _tp(cc["midday_from"]) <= t < _tp(cc["closing_from"]):
        phase = "midday"
    elif t >= _tp(cc["closing_from"]):
        phase = "closing_session"
    else:
        phase = "primary"
    f: dict[str, Any] = {"phase": phase}
    if snap.dte == 0:
        f["expiry_day"] = True
    elif snap.dte == 1:
        f["expiry_t1"] = True
    elif 2 <= snap.dte <= 5:
        f["expiry_week"] = True
    if regime == "C":
        f["regime_c_crush"] = True
    if snap.vix > cc["vix_panic"]:
        f["vix_panic"] = True
    if move_pct <= cc["risk_off_move"] and vchg_pct > 0:
        f["risk_off"] = True
    if broke_y_range or abs(move_pct) >= d11_threshold:
        f["trending"] = True
    elif abs(move_pct) < cc["range_bound_move"]:
        f["range_bound"] = True
    if len(snap.events) > 0:
        f["event_near"] = True
    if raw_d3 <= 1:
        f["thin_liquidity"] = True
    if phase == "closing_session":
        f["closing_session"] = True
    return f
