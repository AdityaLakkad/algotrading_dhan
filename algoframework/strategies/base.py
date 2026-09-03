"""The Strategy contract. Write a strategy in one file; import these.

ARCHITECTURE.md section 3.3. This is the seam the whole framework exists to
protect: a strategy receives a snapshot and a feature frame, and returns a
decision. Nothing else.

**What a strategy does NOT get, and why.**

| Not passed | Reason |
|---|---|
| `Mode` | GUARDRAILS.md I9. A strategy cannot know whether it is paper or live, so it cannot behave differently. That is the only way to guarantee the modes agree. |
| `Clock` | GUARDRAILS.md I1/I2. Time arrives on `Snapshot.ts`, already IST. |
| Broker / DB / network | I1. Same snapshot + same config = identical card, forever. |

Enforced, not requested: `tools/lint` fails any commit importing `os`, `random`,
`httpx`, `time` or calling `datetime.now()` inside `strategies/`.

**Writing one.** Subclass nothing -- `Strategy` is a Protocol, so any object
with these methods qualifies. Declare what you need in `required_features()` and
the capability gate refuses at startup rather than mid-session if a source
cannot supply it. See `strategies/example/` for a complete worked strategy that
is not tied to a specific strategy.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol, runtime_checkable

from algoframework.core.contracts import (
    Decision,
    FeatureRequirements,
    Fill,
    Position,
    Snapshot,
)
from algoframework.core.modes import Mode
from algoframework.features.base import FeatureFrame


@dataclass(frozen=True, slots=True)
class SessionContext:
    """What a strategy learns once, at session start.

    Deliberately not a `Snapshot`: these are session-scoped facts (baselines,
    capital, lot size) that must not change intraday. Baselines are captured
    once and LOCKED (the strategy spec); handing them over here rather
    than on every snapshot makes re-reading them mid-session impossible.
    """

    trade_date: date
    underlying: str
    config_stamp: str
    #: Resolved from the scrip master at session start. Never hardcoded
    #: (GUARDRAILS.md section 2 rule 3).
    lot_size: int
    #: Resolved once from capital (PLAN.md Phase 4), stamped into the session.
    session_capital: float
    #: Strategy-specific parameters, loaded from params.yaml and hashed into
    #: the config stamp. Opaque to the framework.
    params: dict[str, Any] = field(default_factory=dict)
    #: Session baselines, if the strategy declared it needs them.
    baselines: Any = None


@dataclass(frozen=True, slots=True)
class StrategyState:
    """Whatever the strategy needs to carry between evaluations.

    Frozen, and returned rather than mutated: `evaluate()` gets a state and the
    runtime stores what `on_fill()` returns. A strategy that mutated shared
    state in place would make two runs over the same snapshots diverge, which
    is the property I1 exists to guarantee.

    `data` is opaque. The framework persists it and never reads it.
    """

    data: dict[str, Any] = field(default_factory=dict)

    def with_(self, **updates: Any) -> StrategyState:
        """Return a new state with `updates` applied. The only way to change it."""
        return StrategyState(data={**self.data, **updates})


@runtime_checkable
class Strategy(Protocol):
    """Implement these six methods and the framework can run you."""

    #: Stable identifier. Goes into `OrderRequest.strategy_tag`, which is the
    #: SEBI algo ID and has no default (GUARDRAILS.md I10).
    name: str
    #: Bumped on any change that alters a decision. the strategy spec.
    version: str

    def required_features(self) -> FeatureRequirements:
        """What this strategy needs, and what merely degrades without.

        Checked ONCE at session start against the source's declaration. A
        required feature the source reports UNAVAILABLE means the session
        refuses to start -- loudly, at 09:00, rather than silently at 11:27.
        """
        ...

    def cleared_modes(self) -> frozenset[Mode]:
        """Modes this strategy may run in.

        GUARDRAILS.md section 3: a strategy runs in NO mode until explicitly
        cleared. Returning an empty set is the correct default and means
        "not yet approved to run anywhere".
        """
        ...

    def on_session_start(self, ctx: SessionContext) -> StrategyState:
        """Build the initial state. Called once, before the first snapshot."""
        ...

    def evaluate(self, snap: Snapshot, feats: FeatureFrame, state: StrategyState) -> Decision:
        """The whole strategy. PURE.

        Same snapshot + same features + same state must return an identical
        decision, every time, forever. That is what makes an audit possible and
        what makes backtest, paper and live provably the same system.

        Return `Verdict.SKIP` freely -- a SKIP is evidence and is persisted in
        full. Set `live_eligible=False` to say "ENTER, but not with real money";
        the framework honours it and it is the single most valuable de-risking
        mechanism available (ARCHITECTURE.md section 3.4).
        """
        ...

    def on_fill(self, fill: Fill, pos: Position, state: StrategyState) -> StrategyState:
        """React to a fill. Return the new state.

        `pos` is reconstructed from broker fills only (GUARDRAILS.md I6). There
        is no path by which a signal price becomes a position.
        """
        ...


class StrategyBase:
    """Optional convenience base. Subclassing is NOT required.

    Provides safe defaults for the two methods most strategies do not need to
    think about, so a new strategy file can be short. `cleared_modes` returns
    the empty set on purpose -- an inherited default that cleared you for live
    trading would be the worst possible convenience.
    """

    name: str = "unnamed"
    version: str = "0.0.0"

    def required_features(self) -> FeatureRequirements:
        return FeatureRequirements(required=frozenset(), optional={})

    def cleared_modes(self) -> frozenset[Mode]:
        return frozenset()

    def on_session_start(self, ctx: SessionContext) -> StrategyState:
        return StrategyState()

    def on_fill(self, fill: Fill, pos: Position, state: StrategyState) -> StrategyState:
        del fill, pos
        return state

    def evaluate(self, snap: Snapshot, feats: FeatureFrame, state: StrategyState) -> Decision:
        raise NotImplementedError("a strategy must implement evaluate()")
