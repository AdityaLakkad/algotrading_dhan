"""The capability contract. ARCHITECTURE.md section 4."""

from __future__ import annotations

from datetime import timedelta

from algoframework.core.capability import Outcome, check
from algoframework.core.contracts import Availability, FeatureRequirements, SourceCapabilities
from algoframework.core.modes import Mode


class FakeStrategy:
    name = "demo"

    def __init__(self, required: set[str], optional: dict[str, str], cleared: set[Mode]) -> None:
        self._required = frozenset(required)
        self._optional = optional
        self._cleared = frozenset(cleared)

    def required_features(self) -> FeatureRequirements:
        return FeatureRequirements(required=self._required, optional=self._optional)

    def cleared_modes(self) -> frozenset[Mode]:
        return self._cleared


def source(**fields: Availability) -> SourceCapabilities:
    return SourceCapabilities(name="dhan_ws", granularity=timedelta(seconds=1), fields=fields)


def test_run_when_everything_is_available() -> None:
    plan = check(
        FakeStrategy({"ltp", "oi"}, {}, {Mode.PAPER}),
        source(ltp=Availability.AVAILABLE, oi=Availability.AVAILABLE),
        Mode.PAPER,
    )
    assert plan.outcome is Outcome.RUN
    assert plan.degraded_inputs == ()


def test_refuse_when_a_required_feature_is_missing() -> None:
    plan = check(
        FakeStrategy({"ask_bid_ratio"}, {}, {Mode.PAPER}),
        source(ask_bid_ratio=Availability.UNAVAILABLE),
        Mode.PAPER,
    )
    assert plan.outcome is Outcome.REFUSE
    assert plan.may_run is False
    # ARCHITECTURE.md section 4: refusals are SPECIFIC.
    assert "ask_bid_ratio" in plan.describe()
    assert "UNAVAILABLE" in plan.describe()


def test_undeclared_field_counts_as_unavailable() -> None:
    """Silence is not evidence that a field exists."""
    plan = check(
        FakeStrategy({"oi_prev"}, {}, {Mode.PAPER}), source(ltp=Availability.AVAILABLE), Mode.PAPER
    )
    assert plan.outcome is Outcome.REFUSE


def test_run_degraded_names_the_missing_input() -> None:
    """The name flows onto every card and every persisted row."""
    plan = check(
        FakeStrategy({"ltp"}, {"iv_broker": "IV cross-check unavailable"}, {Mode.PAPER}),
        source(ltp=Availability.AVAILABLE, iv_broker=Availability.UNAVAILABLE),
        Mode.PAPER,
    )
    assert plan.outcome is Outcome.RUN_DEGRADED
    assert plan.may_run is True
    assert plan.degraded_inputs == ("iv_broker",)
    assert "IV cross-check unavailable" in plan.describe()


def test_uncleared_mode_refuses_before_anything_else() -> None:
    """A clearance problem must never be masked by a data problem, or vice versa."""
    plan = check(
        FakeStrategy({"ltp"}, {}, set()),  # cleared for nothing
        source(ltp=Availability.UNAVAILABLE),  # ALSO missing data
        Mode.LIVE,
    )
    assert plan.outcome is Outcome.REFUSE
    assert "cleared_modes" in plan.describe()


def test_cleared_for_paper_is_not_cleared_for_live() -> None:
    """GUARDRAILS.md I9 / section 3: clearance is per mode, never blanket."""
    strat = FakeStrategy({"ltp"}, {}, {Mode.PAPER})
    caps = source(ltp=Availability.AVAILABLE)
    assert check(strat, caps, Mode.PAPER).outcome is Outcome.RUN
    assert check(strat, caps, Mode.LIVE).outcome is Outcome.REFUSE


def test_derived_fields_count_as_present() -> None:
    """IV is DERIVED (BSM in-framework), not UNAVAILABLE."""
    plan = check(
        FakeStrategy({"iv"}, {}, {Mode.PAPER}), source(iv=Availability.DERIVED), Mode.PAPER
    )
    assert plan.outcome is Outcome.RUN
