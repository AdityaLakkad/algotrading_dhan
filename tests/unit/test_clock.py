"""I2 -- one clock, injected. GUARDRAILS.md."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from algoframework.core.clock import IST, Clock, RealClock, SimClock, ist_at, require_aware, to_ist
from algoframework.core.errors import ClockError, NaiveDatetimeError


def test_real_clock_is_ist_aware() -> None:
    now = RealClock().now()
    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(hours=5, minutes=30)


def test_sim_and_real_clock_are_interchangeable() -> None:
    """PLAN.md Phase 0 acceptance: SimClock and RealClock interchangeable."""

    def scan(clock: Clock) -> str:
        # A caller that only knows the protocol. It cannot tell them apart.
        return f"{clock.today().isoformat()}T{clock.now().strftime('%H:%M')}"

    sim = SimClock(ist_at(2026, 8, 26, 10, 15))
    assert isinstance(sim, Clock)
    assert isinstance(RealClock(), Clock)
    assert scan(sim) == "2026-08-26T10:15"
    assert scan(RealClock()).count("T") == 1


def test_sim_clock_only_moves_when_moved() -> None:
    sim = SimClock(ist_at(2026, 8, 26, 9, 16))
    first = sim.now()
    assert sim.now() == first  # no drift
    sim.advance(timedelta(minutes=59))
    assert sim.now() == ist_at(2026, 8, 26, 10, 15)


def test_sim_clock_refuses_to_run_backwards() -> None:
    """Time running backwards would break trail monotonicity and bar ordering."""
    sim = SimClock(ist_at(2026, 8, 26, 10, 15))
    with pytest.raises(ClockError):
        sim.advance(timedelta(seconds=-1))
    with pytest.raises(ClockError):
        sim.set_to(ist_at(2026, 8, 26, 9, 16))


def test_naive_datetime_is_refused_loudly() -> None:
    """The I2 failure mode: a naive datetime does arithmetic happily and lies."""
    naive = datetime(2026, 8, 26, 10, 15)
    with pytest.raises(NaiveDatetimeError):
        require_aware(naive)
    with pytest.raises(NaiveDatetimeError):
        to_ist(naive)
    with pytest.raises(NaiveDatetimeError):
        SimClock(naive)


def test_utc_host_does_not_shift_the_session_time() -> None:
    """the strategy spec: a UTC host must not stamp 10:15 IST as 04:45."""
    utc_instant = datetime(2026, 8, 26, 4, 45, tzinfo=UTC)
    assert to_ist(utc_instant).strftime("%H:%M") == "10:15"
    assert to_ist(utc_instant).tzinfo is IST
