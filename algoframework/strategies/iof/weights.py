"""Shadow weighted scoring -- verbatim port of `iof_v2`'s `iof/engine/weights.py`.
`decision_source: static` -> `weighted_adj` is LOGGED, never deciding.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any


def weighted_adj(
    scores: dict[str, int], flags: Iterable[str], cluster_disc: int, cfg: dict[str, Any]
) -> tuple[float, dict[str, float], list[str]]:
    wcfg = cfg["weights"]
    dm = cfg["dims"]["dim_max"]
    w = dict.fromkeys(dm, 1.0)
    fired = []
    for flag in flags:
        prof = wcfg["profiles"].get(flag)
        if prof:
            fired.append(flag)
            for d, m in prof.items():
                w[d] = w[d] * m
    for d in w:
        w[d] = max(wcfg["clamp_lo"], min(wcfg["clamp_hi"], w[d]))
    num = sum(w[d] * scores[d] for d in dm)
    den = sum(w[d] * dm[d] for d in dm)
    wa = 0.0
    if den > 0:
        wa = round(num / den * 33.0 + cluster_disc, 1)
    return wa, w, fired
