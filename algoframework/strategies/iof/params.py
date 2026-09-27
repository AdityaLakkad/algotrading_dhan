"""`strategy_params.iof` -> the `cfg` dict the ported IOF engine consumes.

This is the *actual* consolidated `iof/config/params.yaml` from the working
`iof_v2` build, dropped verbatim under `strategy_params.iof` in
`config/framework.yaml`. `require_iof_config` checks the blocks the engine reads
are all present and refuses -- naming the gaps -- otherwise (the F-109 pattern,
now backed by real values).

The block is opaque to the framework and hashed into the config stamp (I8), so a
session on a different set is a different cohort -- which is correct.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from algoframework.core.errors import MissingConfigKeyError

#: Top-level blocks the ported engine reads. `indices` must also carry the
#: traded underlying with `d11_threshold_pct` and `lot_size`.
_REQUIRED_BLOCKS = (
    "regime",
    "dq",
    "events",
    "oi_guard",
    "dims",
    "clusters",
    "tiers",
    "conviction",
    "antitrap",
    "targets",
    "context",
    "weights",
    "data",
    "indices",
)

#: Per-dimension sub-keys under `dims` (besides `dim_max`).
_REQUIRED_DIMS = ("dim_max", "d1", "d2", "d3", "d5", "d6", "d7", "d8", "d9", "d10", "d12")


class IofParamsIncomplete(MissingConfigKeyError):
    """`strategy_params.iof` is missing a block the engine needs."""

    reason = "iof_params_incomplete"


def require_iof_config(
    raw: Mapping[str, Any] | None, *, underlying: str, stamp: str
) -> dict[str, Any]:
    """Return the validated `cfg` dict, or refuse naming every gap."""
    cfg = dict(raw or {})

    missing = [b for b in _REQUIRED_BLOCKS if b not in cfg or cfg[b] is None]
    if missing:
        raise IofParamsIncomplete(
            "strategy_params.iof is incomplete -- IOF will not score until every "
            "block is set. Paste iof_v2's iof/config/params.yaml under "
            "strategy_params.iof in config/framework.yaml (docs/FINDINGS.md F-109). "
            f"Missing blocks: {', '.join(missing)}"
        )

    dims = cfg.get("dims", {})
    dim_gaps = [k for k in _REQUIRED_DIMS if k not in dims]
    if dim_gaps:
        raise IofParamsIncomplete(f"strategy_params.iof.dims is missing: {', '.join(dim_gaps)}")

    idx = cfg.get("indices", {})
    if underlying not in idx:
        raise IofParamsIncomplete(
            f"strategy_params.iof.indices has no entry for {underlying!r} "
            f"(need d11_threshold_pct and lot_size). Present: {sorted(idx)}"
        )
    for key in ("d11_threshold_pct", "lot_size"):
        if key not in idx[underlying]:
            raise IofParamsIncomplete(f"strategy_params.iof.indices.{underlying} needs {key!r}")

    cfg["_stamp"] = stamp
    return cfg
