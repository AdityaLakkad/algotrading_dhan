"""Chain throttle and the staleness gate. Fake clock throughout."""

from __future__ import annotations

from datetime import timedelta
from itertools import pairwise

import pytest

from algoframework.core.clock import SimClock, ist_at
from algoframework.core.contracts import MarketMode
from algoframework.core.errors import StaleSnapshotError
from algoframework.data.staleness import ComponentAge, assert_fresh, evaluate
from algoframework.data.throttle import MinIntervalThrottle

T0 = ist_at(2026, 8, 27, 10, 15)


# --- throttle: PLAN.md Phase 1 "fake-clock rate-limit test" --------------


def test_chain_poller_never_exceeds_one_call_per_three_seconds() -> None:
    """PLAN.md Phase 1 acceptance, simulated over a burst."""
    clock = SimClock(T0)
    throttle = MinIntervalThrottle(timedelta(seconds=3), clock=clock)

    calls: list[float] = []
    for _ in range(200):  # hammer it
        if throttle.ready():
            throttle.record_call()
            calls.append(clock.now().timestamp())
        clock.advance(timedelta(milliseconds=250))

    assert len(calls) > 5, "expected several calls over the simulated window"
    gaps = [b - a for a, b in pairwise(calls)]
    assert min(gaps) >= 3.0, f"throttle allowed a {min(gaps):.2f}s gap"


def test_first_call_is_allowed_immediately() -> None:
    throttle = MinIntervalThrottle(timedelta(seconds=3), clock=SimClock(T0))
    assert throttle.ready()
    assert throttle.time_until_ready() == timedelta(0)


def test_boundary_is_inclusive_at_exactly_the_interval() -> None:
    clock = SimClock(T0)
    throttle = MinIntervalThrottle(timedelta(seconds=3), clock=clock)
    throttle.record_call()
    clock.advance(timedelta(seconds=2, milliseconds=999))
    assert not throttle.ready()
    clock.advance(timedelta(milliseconds=1))
    assert throttle.ready()


def test_time_until_ready_counts_down() -> None:
    clock = SimClock(T0)
    throttle = MinIntervalThrottle(timedelta(seconds=3), clock=clock)
    throttle.record_call()
    clock.advance(timedelta(seconds=1))
    assert throttle.time_until_ready() == timedelta(seconds=2)


def test_stamping_before_the_request_is_what_makes_a_slow_call_safe() -> None:
    """A 20s request must not then get a further 3s of allowance.

    record_call() is documented as "call BEFORE the request". This asserts the
    consequence: elapsed time is measured from the request going out, so a slow
    endpoint cannot silently raise the effective call rate.
    """
    clock = SimClock(T0)
    throttle = MinIntervalThrottle(timedelta(seconds=3), clock=clock)
    throttle.record_call()  # request goes out
    clock.advance(timedelta(seconds=20))  # ...and takes 20s to come back
    assert throttle.ready()  # cooldown already elapsed during the call


# --- staleness ------------------------------------------------------------


def _age(name: str, seconds: float, *, exchange: bool = True) -> ComponentAge:
    return ComponentAge(name=name, ts=T0 - timedelta(seconds=seconds), is_exchange_time=exchange)


def test_stale_snapshot_is_rejected_above_300s() -> None:
    """PLAN.md Phase 1 acceptance / the strategy spec."""
    clock = SimClock(T0)
    with pytest.raises(StaleSnapshotError, match="301"):
        assert_fresh((_age("chain", 301),), clock=clock)


def test_exactly_300s_is_fresh() -> None:
    """The gate is `> 300`, so 300 passes."""
    verdict = evaluate((_age("chain", 300),), clock=SimClock(T0))
    assert verdict.fresh and verdict.market_mode is MarketMode.NORMAL


def test_the_oldest_component_decides() -> None:
    """ARCHITECTURE.md section 5.2: a fresh tick does not rescue a stale chain."""
    verdict = evaluate((_age("ws", 0.2), _age("chain", 400)), clock=SimClock(T0))
    assert not verdict.fresh
    assert verdict.oldest is not None and verdict.oldest.name == "chain"
    assert verdict.market_mode is MarketMode.STALE


def test_no_components_is_stale_not_fresh() -> None:
    """ "We measured nothing" must never read as "everything is current"."""
    verdict = evaluate((), clock=SimClock(T0))
    assert not verdict.fresh
    assert verdict.age_seconds == float("inf")


def test_receive_time_components_are_named_as_unverifiable() -> None:
    """FINDINGS.md F-084: the chain has no exchange time, so its age measures
    our poller, not the broker's freshness. That must be visible on the card."""
    verdict = evaluate((_age("chain", 10, exchange=False), _age("ws", 1)), clock=SimClock(T0))
    assert verdict.fresh
    assert verdict.unverifiable == ("chain",)


def test_checked_after_the_pull_is_what_catches_a_slow_broker() -> None:
    """the strategy spec: "checked again *after* the pull".

    A pull that starts fresh and takes 320s to return is stale on arrival. Only
    the post-pull check sees it, because the pre-pull check ran when the data
    was still young.
    """
    clock = SimClock(T0)
    component = ComponentAge(name="chain", ts=clock.now(), is_exchange_time=True)
    assert evaluate((component,), clock=clock).fresh  # before the pull

    clock.advance(timedelta(seconds=320))  # the pull drags
    assert not evaluate((component,), clock=clock).fresh  # after the pull
