"""One CSV row per scan -- the signal log of STRATEGY.md Part 5.

`iof_signals.db` / `logs/signals_<day>.csv` in the original build; here it is an
append-only CSV the runner writes from `Decision.reasoning` (which the strategy
fills on every card, live or not). Not a `print` -- a file.

The column set is IOF-shaped (a `d1..d12` block, `regime`, anti-traps). A
non-IOF strategy still gets a row; the columns it does not populate are blank.
"""

from __future__ import annotations

import csv
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from algoframework.core.contracts import Decision, Snapshot

COLUMNS = [
    "ts_ist",
    "index",
    "spot",
    "dte",
    "regime",
    "vix_chg",
    "pcr",
    "chosen_side",
    "tier",
    "d1",
    "d2",
    "d3",
    "d4",
    "d5",
    "d6",
    "d7",
    "d8",
    "d9",
    "d10",
    "d11",
    "d12",
    "raw",
    "cluster_disc",
    "adj",
    "weighted_adj",
    "ce_adj",
    "pe_adj",
    "verdict",
    "anti_traps",
    "live",
    "lots",
    "decision",
    "reasons",
]

#: Anti-trap code -> the human phrase used in the `reasons` column
#: (STRATEGY.md Step 12).
_AT_PHRASE = {
    "AT1": "AT1 oi_label_lying",
    "AT2": "AT2 no_price_confirm",
    "AT3": "AT3 dead_tape",
    "AT4": "AT4 wait_no_follow_through: ENTER->WATCH",
    "AT5": "AT5 premature_watch_entry",
    "AT6": "AT6 kinetic_fail: LOG-ONLY",
    "AT7": "AT7 premium_dislocation",
}

_GATE_PHRASE = {
    "regime_c_crush": "Regime C crush veto: SIT-OUT",
    "no_atm_chain": "No ATM chain",
}


def _blank(v: Any) -> Any:
    return "" if v is None else v


def _num(v: Any) -> Any:
    """Render 24.0 as ``24`` but keep 24.5; leave non-numbers untouched."""
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


def _human_decision(verdict: str, live: bool, gate: str | None) -> str:
    if gate == "regime_c_crush" or verdict == "SIT_OUT":
        return "SIT-OUT"
    if verdict == "ENTER":
        return "TAKE" if live else "LOG-ONLY"
    if verdict == "WATCH":
        return "WATCH"
    return "SKIP"


def _reasons(r: Mapping[str, Any]) -> str:
    gate = r.get("gate")
    if gate:
        if gate.startswith("dq_"):
            return f"DQ fail ({gate})"
        return _GATE_PHRASE.get(gate, str(gate))

    parts = [_AT_PHRASE.get(at, at) for at in r.get("anti_traps", [])]
    if r.get("suppressed"):
        parts.append(str(r["suppressed"]))
    if not parts:
        if r.get("tier") == "T3":
            parts.append("tier T3 (always SKIP)")
        elif r.get("live"):
            parts.append("clean live signal")
        elif r.get("hard_skips_CE") and r.get("hard_skips_PE"):
            parts.append("both sides hard-skipped")
    return " | ".join(str(p) for p in parts)


def _row(snap: Snapshot, decision: Decision) -> list[Any]:
    r = dict(decision.reasoning)
    side = r.get("side")

    scores = r.get("chosen_scores") or r.get(f"scores_{side}") or {}
    dims = [_num(scores.get(f"d{i}")) for i in range(1, 13)]

    disc = r.get("cluster_discount")
    cluster_disc = "" if disc is None else _num(disc)  # already signed negative

    traps = r.get("anti_traps") or []
    verdict = r.get("verdict", decision.verdict.value.upper())
    live = bool(r.get("live", decision.live_eligible))

    return [
        f"{snap.ts:%Y-%m-%d %H:%M:%S}",
        snap.underlying,
        _num(snap.spot),
        _blank(r.get("dte")),
        _blank(r.get("regime")),
        _blank(r.get("vix_chg")),
        _blank(r.get("pcr")),
        _blank(side),
        _blank(r.get("tier")),
        *dims,
        _num(r.get("raw_score")),
        cluster_disc,
        _num(r.get("adj")),
        _num(r.get("weighted_adj")),
        _num(r.get("adj_CE")),
        _num(r.get("adj_PE")),
        verdict,
        "+".join(t.lower() for t in traps),
        int(live),
        _blank(r.get("lots", decision.size_lots)),
        _human_decision(verdict, live, r.get("gate")),
        _reasons(r),
    ]


class SignalCsvWriter:
    """Append-only. Writes the header once, then a row per `write()`."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fresh = not path.exists() or path.stat().st_size == 0
        self._fh = path.open("a", newline="", encoding="utf-8")
        self._writer = csv.writer(self._fh)
        if fresh:
            self._writer.writerow(COLUMNS)
            self._fh.flush()

    def write(self, snap: Snapshot, decision: Decision) -> None:
        self._writer.writerow(_row(snap, decision))
        self._fh.flush()

    def close(self) -> None:
        self._fh.close()
