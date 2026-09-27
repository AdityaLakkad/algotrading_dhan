"""One wide CSV row per scan carrying BOTH sides' scores.

`signal_csv.py` logs the *chosen* side's `d1..d12`. This log sits beside it and
carries CE and PE side by side -- `ce_d1..ce_d12` / `pe_d1..pe_d12`, each side's
raw, cluster discount, adjusted score and hard skips -- plus the `spread`
(`|ce_adj - pe_adj|`) the operator's side-divergence rule of 2026-09-27 keys on,
and whether that rule fired.

Append-only, same shape of writer as `SignalCsvWriter`. A strategy that does not
score two sides still gets a row; its side columns are blank.
"""

from __future__ import annotations

import csv
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from algoframework.core.contracts import Decision, Snapshot

_SIDE_COLS = ("raw", "cluster_disc", "adj", "hard_skips")

COLUMNS = [
    "ts_ist",
    "index",
    "spot",
    "atm_strike",
    "dte",
    "regime",
    "vix_chg",
    "pcr",
    *(f"ce_d{i}" for i in range(1, 13)),
    *(f"ce_{c}" for c in _SIDE_COLS),
    *(f"pe_d{i}" for i in range(1, 13)),
    *(f"pe_{c}" for c in _SIDE_COLS),
    "spread",
    "spread_rule_fired",
    "chosen_side",
    "tier",
    "verdict",
    "live",
    "lots",
    "anti_traps",
    "entry_ref",
    "trade_strike",
    "trade_entry",
]


def _blank(v: Any) -> Any:
    return "" if v is None else v


def _num(v: Any) -> Any:
    """Render 24.0 as ``24`` but keep 24.5; leave non-numbers untouched."""
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


def _side_block(r: dict[str, Any], side: str) -> list[Any]:
    scores = r.get(f"scores_{side}") or {}
    skips = r.get(f"hard_skips_{side}") or []
    return [
        *(_num(scores.get(f"d{i}")) for i in range(1, 13)),
        _num(r.get(f"raw_{side}")),
        _num(r.get(f"cluster_discount_{side}")),
        _num(r.get(f"adj_{side}")),
        ",".join(str(s) for s in skips),
    ]


def _row(snap: Snapshot, decision: Decision) -> list[Any]:
    r = dict(decision.reasoning)
    # The leg that would actually be bought -- ATM offset by ladder.strike_selection.
    leg = r.get("trade_leg")
    trade_strike: Any = ""
    trade_entry: Any = ""
    if isinstance(leg, Mapping):
        trade_strike, trade_entry = _num(leg.get("strike")), _num(leg.get("entry"))
    elif r.get("trade_leg_refused"):
        trade_strike = trade_entry = "REFUSED"
    verdict = r.get("verdict", decision.verdict.value.upper())
    traps = r.get("anti_traps") or []
    return [
        f"{snap.ts:%Y-%m-%d %H:%M:%S}",
        snap.underlying,
        _num(snap.spot),
        _num(r.get("atm_strike")),
        _blank(r.get("dte")),
        _blank(r.get("regime")),
        _blank(r.get("vix_chg")),
        _blank(r.get("pcr")),
        *_side_block(r, "CE"),
        *_side_block(r, "PE"),
        _num(r.get("side_spread")),
        int(bool(r.get("spread_rule_fired"))),
        _blank(r.get("side")),
        _blank(r.get("tier")),
        verdict,
        int(bool(r.get("live", decision.live_eligible))),
        _blank(r.get("lots", decision.size_lots)),
        "+".join(t.lower() for t in traps),
        _num(r.get("entry_ref")),
        trade_strike,
        trade_entry,
    ]


class BothSidesCsvWriter:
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
