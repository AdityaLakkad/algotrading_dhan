"""The capability contract.

ARCHITECTURE.md section 4. This is how one strategy goes live while another
only paper-trades, **without either running on invented data**.

Evaluated ONCE at session start, before the first tick. Three outcomes:

  RUN            every required feature available
  RUN_DEGRADED   an optional feature missing; named on every card and row
  REFUSE         a required feature missing, or mode not cleared

Refusals are specific. A refusal that says "capability check failed" is useless
at 09:14; one that names the strategy, the mode, the source, the field and what
depends on it is actionable.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from algoframework.core.contracts import Availability, FeatureRequirements, SourceCapabilities
from algoframework.core.modes import Mode, is_cleared


class Outcome(Enum):
    RUN = "run"
    RUN_DEGRADED = "run_degraded"
    REFUSE = "refuse"


@dataclass(frozen=True, slots=True)
class RunPlan:
    """The result of a capability check.

    ``degraded_inputs`` flows straight onto ``Decision.degraded_inputs`` and
    onto every persisted row, so a card produced without, say, ``ask_bid_ratio``
    is permanently marked as such. Six months later that is the difference
    between usable evidence and a mystery.
    """

    outcome: Outcome
    strategy: str
    mode: Mode
    source: str
    degraded_inputs: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()

    @property
    def may_run(self) -> bool:
        return self.outcome is not Outcome.REFUSE

    def describe(self) -> str:
        head = (
            f"{self.outcome.value.upper()}: strategy={self.strategy} "
            f"mode={self.mode} source={self.source}"
        )
        if not self.reasons:
            return head
        return head + "\n" + "\n".join(f"  {r}" for r in self.reasons)


class StrategyLike(Protocol):
    """Structural description of what check() needs from a strategy.

    A Protocol, not a base class: ``core`` must not depend on the strategy
    layer, and a strategy must not have to inherit anything to be checkable.
    """

    name: str

    def required_features(self) -> FeatureRequirements: ...
    def cleared_modes(self) -> frozenset[Mode]: ...


def check(strategy: StrategyLike, source: SourceCapabilities, mode: Mode) -> RunPlan:
    """RUN | RUN_DEGRADED(named inputs) | REFUSE(specific reason).

    Mode clearance is checked FIRST. A strategy not cleared for live must
    refuse before anything else is considered, so that a data problem can never
    mask a clearance problem or vice versa.
    """
    name = getattr(strategy, "name", strategy.__class__.__name__)
    cleared = strategy.cleared_modes()

    if not is_cleared(mode, cleared):
        allowed = sorted(m.value for m in cleared) or ["<none>"]
        return RunPlan(
            outcome=Outcome.REFUSE,
            strategy=name,
            mode=mode,
            source=source.name,
            reasons=(
                f"mode {mode} is not in cleared_modes({allowed})",
                "GUARDRAILS.md section 3: a strategy runs in no mode until explicitly cleared",
            ),
        )

    reqs = strategy.required_features()

    missing_required: list[str] = []
    for feature in sorted(reqs.required):
        if source.availability(feature) is Availability.UNAVAILABLE:
            missing_required.append(feature)

    if missing_required:
        return RunPlan(
            outcome=Outcome.REFUSE,
            strategy=name,
            mode=mode,
            source=source.name,
            reasons=tuple(
                f"required feature {f!r} -> source reports UNAVAILABLE" for f in missing_required
            ),
        )

    degraded: list[str] = []
    degraded_reasons: list[str] = []
    for feature in sorted(reqs.optional):
        if source.availability(feature) is Availability.UNAVAILABLE:
            degraded.append(feature)
            degraded_reasons.append(
                f"optional feature {feature!r} missing -> {reqs.optional[feature]}"
            )

    if degraded:
        return RunPlan(
            outcome=Outcome.RUN_DEGRADED,
            strategy=name,
            mode=mode,
            source=source.name,
            degraded_inputs=tuple(degraded),
            reasons=tuple(degraded_reasons),
        )

    return RunPlan(outcome=Outcome.RUN, strategy=name, mode=mode, source=source.name)
