"""Tier, decision table, risk flags, conviction gate -- verbatim port of
`iof_v2`'s `iof/engine/tiers.py`.
"""

from __future__ import annotations

from typing import Any


def tier(d1: int, d2: int, cfg: dict[str, Any]) -> str:
    t = cfg["tiers"]
    if d1 >= t["t1"]["d1_min"] and d2 >= t["t1"]["d2_min"]:
        return "T1"
    if d1 + d2 >= t["t2_sum_min"]:
        return "T2"
    return "T3"


def decide(adj: float, tr: str, cfg: dict[str, Any]) -> tuple[str, int]:
    """(verdict, table_lots). T3 ALWAYS SKIP. Half-open bands (top inclusive)."""
    if tr == "T3":
        return "SKIP", 0
    table = cfg["tiers"]["table"]
    for i, (lo, hi, verdict, lots_t1, lots_t2) in enumerate(table):
        top = (adj <= hi) if i == 0 else (adj < table[i - 1][0])
        if lo <= adj and top:
            return verdict, (lots_t1 if tr == "T1" else lots_t2)
    return "SKIP", 0


def collect_risk_flags(
    scores: dict[str, int], ctx_flags: dict[str, Any], dq_flags: list[str], notes: dict[str, Any]
) -> list[str]:
    del notes
    rf = []
    if scores["d7"] <= -2:
        rf.append("d7_reduce_lot")
    if scores["d12"] == -1:
        rf.append("d12_expensive")
    for f in ("vix_panic", "event_near", "thin_liquidity", "risk_off"):
        if ctx_flags.get(f):
            rf.append(f)
    if "dq_pcr_conflict" in dq_flags:
        rf.append("dq_pcr_conflict")
    return rf


def conviction_gate(
    verdict: str,
    tr: str,
    adj: float,
    table_lots: int,
    risk_flags: list[str],
    at_forced_log_only: bool,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    c = cfg["conviction"]
    live_min = c["live_min"]
    if "d12_expensive" in risk_flags:
        live_min = max(live_min, c["d12_expensive_min"])
    if len(risk_flags) >= c["many_flags_n"]:
        live_min = max(live_min, c["many_flags_min"])
    lots = table_lots
    if "d7_reduce_lot" in risk_flags:
        lots = max(0, lots - 1)
    live = (verdict == "ENTER") and (tr == "T1") and (adj >= live_min) and lots > 0
    reason = ""
    if live:
        lots = min(lots, c["live_max_lots"])
    else:
        lots, reason = 0, ("LOG-ONLY (pre-Gate-1)" if verdict == "ENTER" else "")
    if live and at_forced_log_only:  # FINAL ENFORCEMENT
        live, lots, reason = False, 0, "anti-trap forced LOG-ONLY"
    return {"live": live, "lots": lots, "live_min": live_min, "reason": reason}
