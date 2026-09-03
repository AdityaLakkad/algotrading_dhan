"""Capabilities must be HONEST -- asserted against the real payload.

PLAN.md Phase 1 acceptance: "capabilities() reports UNAVAILABLE accurately for
fields the source lacks."

A source that claims a field it cannot deliver defeats the whole capability
contract, and it fails silently: the strategy runs on a value that was never
there. So this test reads the saved fixture and checks the declaration against
what the payload actually contains, rather than against the docstring.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from algoframework.core.capability import Outcome, check
from algoframework.core.clock import SimClock, ist_at
from algoframework.core.contracts import Availability, FeatureRequirements, SourceCapabilities
from algoframework.core.modes import Mode
from algoframework.data.sources.dhan_rest import CHAIN_FIELDS, DhanRestSource
from algoframework.data.sources.replay import ReplayAdapter

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "dhan"


@pytest.fixture(scope="module")
def leg() -> dict[str, Any]:
    payload = json.loads((FIXTURES / "chain_nifty_20260901.json").read_text())
    node: dict[str, Any] = payload["data"]["oc"]["24150.000000"]["ce"]
    return node


def _caps() -> SourceCapabilities:
    src = DhanRestSource("1", "tok", clock=SimClock(ist_at(2026, 8, 27, 12, 0)))
    return src.capabilities()


def test_every_field_declared_AVAILABLE_is_actually_in_the_payload(
    leg: dict[str, Any],
) -> None:
    """The honesty check, in the direction that matters most."""
    from algoframework.data.normalize import CHAIN_FIELD_MAP

    caps = _caps()
    for canonical, dhan_key in CHAIN_FIELD_MAP.items():
        if caps.availability(canonical) is Availability.AVAILABLE:
            assert dhan_key in leg, f"declared AVAILABLE but absent from payload: {canonical}"


def test_ts_exchange_is_declared_unavailable(leg: dict[str, Any]) -> None:
    """FINDINGS.md F-084 -- and the payload confirms there is no time field."""
    assert _caps().availability("ts_exchange") is Availability.UNAVAILABLE
    assert not any("time" in k.lower() or "stamp" in k.lower() for k in leg)


def test_iv_is_derived_not_available_from_the_broker() -> None:
    """GUARDRAILS.md section 2 rule 11: BSM in-framework; broker IV is a cross-check."""
    caps = _caps()
    assert caps.availability("iv") is Availability.DERIVED
    assert caps.availability("delta") is Availability.DERIVED
    assert caps.availability("iv_broker") is Availability.AVAILABLE


def test_undeclared_fields_read_as_unavailable() -> None:
    assert _caps().availability("nonexistent_field") is Availability.UNAVAILABLE


def test_a_strategy_needing_exchange_time_is_refused_by_the_capability_gate() -> None:
    """The declaration is not decoration -- it changes what may run.

    This is the mechanism ARCHITECTURE.md section 4 exists for: a strategy that
    genuinely needs exchange-time freshness cannot silently run on receive time.
    """

    class NeedsExchangeTime:
        name = "needs-ts"

        def required_features(self) -> FeatureRequirements:
            return FeatureRequirements(required=frozenset({"ltp", "ts_exchange"}), optional={})

        def cleared_modes(self) -> frozenset[Mode]:
            return frozenset({Mode.PAPER})

    plan = check(NeedsExchangeTime(), _caps(), Mode.PAPER)
    assert plan.outcome is Outcome.REFUSE
    assert "ts_exchange" in plan.describe()


def test_a_strategy_needing_only_chain_fields_runs() -> None:
    class ChainOnly:
        name = "chain-only"

        def required_features(self) -> FeatureRequirements:
            return FeatureRequirements(
                required=frozenset({"ltp", "oi", "oi_prev", "bid", "ask"}),
                optional={"iv_broker": "IV cross-check unavailable"},
            )

        def cleared_modes(self) -> frozenset[Mode]:
            return frozenset({Mode.PAPER})

    assert check(ChainOnly(), _caps(), Mode.PAPER).outcome is Outcome.RUN


def test_chain_fields_declaration_has_no_stray_entries() -> None:
    """Every declared key should be something a consumer can ask for."""
    assert "ltp" in CHAIN_FIELDS and "ts_exchange" in CHAIN_FIELDS
    assert all(isinstance(v, Availability) for v in CHAIN_FIELDS.values())


# --- the replay seam ------------------------------------------------------


def test_replay_adapter_is_a_stub_that_refuses_loudly() -> None:
    """PLAN.md Phase 1 task 8; ARCHITECTURE.md section 7.

    The seam must exist and must not pretend to work. A stub that returns empty
    data instead of raising is worse than no stub.
    """
    with pytest.raises(NotImplementedError, match="v1 seam"):
        ReplayAdapter()


def test_replay_stub_names_why_it_is_not_implemented() -> None:
    try:
        ReplayAdapter()
    except NotImplementedError as exc:
        assert "PLAN.md" in str(exc) and "v2" in str(exc)


# --- the raw-field / derived-feature bridge (F-102) -----------------------


def test_derived_features_are_available_when_their_inputs_are() -> None:
    """docs/FINDINGS.md F-102.

    A source declares what the BROKER sends; a strategy declares what it THINKS
    IN. Without this bridge the gate refuses every strategy that asks for a
    derived feature, however healthy the feed -- which is exactly what happened
    on the first live paper run.
    """
    from algoframework.features.availability import with_derived

    caps = with_derived(_caps())
    assert caps.availability("spot_move_pct") is Availability.DERIVED
    assert caps.availability("atm_strike") is Availability.DERIVED
    assert caps.availability("pcr") is Availability.DERIVED
    assert caps.availability("max_pain") is Availability.DERIVED


def test_a_derived_feature_stays_unavailable_without_its_inputs() -> None:
    """The refusal must be preserved where it belongs."""
    from datetime import timedelta

    from algoframework.features.availability import can_derive, with_derived

    no_oi = SourceCapabilities(
        name="ltp_only",
        granularity=timedelta(seconds=1),
        fields={"ltp": Availability.AVAILABLE, "spot": Availability.AVAILABLE},
    )
    caps = with_derived(no_oi)
    assert caps.availability("spot_move_pct") is Availability.DERIVED
    assert caps.availability("pcr") is Availability.UNAVAILABLE, "pcr needs oi"
    assert not can_derive("pcr", no_oi)
    assert not can_derive("a_feature_nobody_declared", no_oi)


def test_the_bridge_does_not_downgrade_a_directly_supplied_field() -> None:
    from algoframework.features.availability import with_derived

    caps = with_derived(_caps())
    assert caps.availability("ltp") is Availability.AVAILABLE
    assert caps.availability("ts_exchange") is Availability.UNAVAILABLE


def test_the_example_strategy_passes_the_gate_against_the_real_source() -> None:
    """End to end: the exact check the live paper runner performs."""
    from algoframework.features.availability import with_derived
    from algoframework.strategies.example.strategy import MomentumExample

    plan = check(MomentumExample(), with_derived(_caps()), Mode.PAPER)
    assert plan.outcome is Outcome.RUN, plan.describe()
