"""Execution modes and the cleared-modes gate.

ARCHITECTURE.md section 2 lists this module; no phase in PLAN.md owned it.
See docs/FINDINGS.md F-060.

GUARDRAILS.md I9: ``Mode`` is never passed to ``Strategy.evaluate()``. A
strategy cannot observe whether it is paper or live. This module exists for the
*framework* to reason about mode -- at the capability gate and at broker
selection -- not for strategies to read.
"""

from __future__ import annotations

from enum import Enum


class Mode(Enum):
    """Where a session is running.

    BACKTEST is declared now and unreachable in v1: PLAN.md defers the backtest
    engine to v2, but ARCHITECTURE.md section 7 requires the seam to exist so
    adding it later is not a rewrite.
    """

    BACKTEST = "backtest"
    PAPER = "paper"
    LIVE = "live"

    def __str__(self) -> str:
        return self.value


#: GUARDRAILS.md section 3: a strategy runs in NO mode until explicitly
#: cleared. The default is empty, never "all".
NO_MODES: frozenset[Mode] = frozenset()


def is_cleared(mode: Mode, cleared: frozenset[Mode]) -> bool:
    """Is ``mode`` in the strategy's cleared set?

    Deliberately trivial. It exists as a named function so the check has one
    call site that a test can assert on, rather than an ``in`` scattered
    through the runtime.
    """
    return mode in cleared


def parse_cleared_modes(raw: object) -> frozenset[Mode]:
    """Turn a config value into a cleared-modes set.

    An absent or empty value yields the empty set, per GUARDRAILS.md section 3.
    An unrecognised mode name raises rather than being dropped -- a typo in
    ``cleared_modes: [liv]`` must not silently mean "cleared for nothing", which
    would look identical to a deliberate lockout.
    """
    if raw is None:
        return NO_MODES
    if not isinstance(raw, (list, tuple, set, frozenset)):
        raise ValueError(f"cleared_modes must be a list of mode names, got {type(raw).__name__}")

    out: set[Mode] = set()
    valid = {m.value for m in Mode}
    for item in raw:
        if not isinstance(item, str):
            raise ValueError(f"cleared_modes entries must be strings, got {item!r}")
        name = item.strip().lower()
        if name not in valid:
            raise ValueError(f"unknown mode {item!r}; valid modes are {sorted(valid)}")
        out.add(Mode(name))
    return frozenset(out)
