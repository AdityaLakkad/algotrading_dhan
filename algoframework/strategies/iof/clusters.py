"""Cluster discounts -- verbatim port of `iof_v2`'s `iof/engine/clusters.py`.
Reads RAW scores; adj = raw + total_discount (discount is negative or 0).
"""

from __future__ import annotations

from typing import Any


def discount(scores: dict[str, int], cfg: dict[str, Any]) -> tuple[int, list[str]]:
    dm = cfg["dims"]["dim_max"]
    cl = cfg["clusters"]
    total, notes = 0, []
    n = sum(1 for d in cl["volatility"]["dims"] if scores[d] >= dm[d])
    for need, disc in cl["volatility"]["rules"]:  # highest satisfied rule wins
        if n >= need:
            total += disc
            notes.append(f"vol_cluster n={n} {disc}")
            break
    for grp in ("flow", "momentum"):
        dims = cl[grp]["dims"]
        if all(scores[d] >= dm[d] for d in dims):
            disc = cl[grp]["all_max_discount"]
            total += disc
            notes.append(f"{grp}_cluster {disc}")
    return total, notes
