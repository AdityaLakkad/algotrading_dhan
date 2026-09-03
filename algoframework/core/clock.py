"""The single source of wall-clock truth.

GUARDRAILS.md I2: all wall-clock reads go through an injected ``Clock``.
``RealClock`` is IST (Asia/Kolkata). ``SimClock`` is for replay.

This module is the ONLY place in the tree permitted to call ``datetime.now``.
``tools/lint`` enforces that, and the strategy spec spells out the cost
of getting it wrong: a naive ``datetime.now()`` on a UTC host stamps a 10:15
IST scan as 04:45 and silently corrupts D7's noon switch, D8's ladder and 13:30
override, D10 theta, context phases and the straddle/candle selector. Every one
of those produces a plausible card. None of them is right.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, tzinfo
from typing import Protocol, runtime_checkable
from zoneinfo import ZoneInfo

from algoframework.core.errors import ClockError, NaiveDatetimeError

#: The exchange timezone. Every timestamp in this system is IST-aware.
IST: tzinfo = ZoneInfo("Asia/Kolkata")

#: Session boundaries, IST. the strategy spec.
MARKET_OPEN: time = time(9, 15)
MARKET_SCAN_CLOSE: time = time(15, 35)


@runtime_checkable
class Clock(Protocol):
    """Injected time source.

    Deliberately minimal: ``now()`` and ``today()``. A strategy never receives
    one of these (GUARDRAILS.md I1) -- it is for the runtime, the gates and the
    feature layer.
    """

    def now(self) -> datetime:
        """Current instant, timezone-aware, in IST."""
        ...

    def today(self) -> date:
        """Current IST calendar date."""
        ...


def require_aware(ts: datetime, *, what: str = "timestamp") -> datetime:
    """Assert a datetime carries a timezone, and return it.

    A module-boundary precondition (WORKFLOW.md section 7). Naive datetimes are
    the failure mode I2 exists to prevent, and they are silent: arithmetic on
    them succeeds and produces a plausible wrong answer.
    """
    if ts.tzinfo is None or ts.tzinfo.utcoffset(ts) is None:
        raise NaiveDatetimeError(f"{what} has no timezone: {ts!r}")
    return ts


def to_ist(ts: datetime) -> datetime:
    """Convert an aware datetime to IST. Refuses naive input."""
    return require_aware(ts).astimezone(IST)


class RealClock:
    """Wall clock, pinned to IST.

    The host may be set to any timezone; this class does not care, because it
    converts explicitly rather than trusting local time. PLAN.md Phase 5 drills
    "host clock set to UTC -> preflight refuses to start" -- that check belongs
    to preflight, and this class is what makes the correct answer available
    regardless.
    """

    __slots__ = ()

    def now(self) -> datetime:
        # The one sanctioned datetime.now() in the tree. tools/lint allows it
        # here and nowhere else.
        return datetime.now(tz=IST)

    def today(self) -> date:
        return self.now().date()

    def __repr__(self) -> str:
        return "RealClock(tz=Asia/Kolkata)"


class SimClock:
    """Deterministic clock for replay and tests.

    Time only moves when someone moves it. There is no drift, no wall-clock
    read, and no way for a test to be flaky because a boundary was crossed
    mid-run -- which matters because this system is built almost entirely from
    threshold comparisons against the clock (WORKFLOW.md section 4).
    """

    __slots__ = ("_now",)

    def __init__(self, start: datetime) -> None:
        self._now = to_ist(start)

    def now(self) -> datetime:
        return self._now

    def today(self) -> date:
        return self._now.date()

    def advance(self, delta: timedelta) -> datetime:
        """Move forward. Refuses to go backwards.

        Time running backwards would let a replay produce a bar that closes
        before it opens, and would break the monotonicity the trail depends on.
        """
        if delta < timedelta(0):
            raise ClockError(f"SimClock cannot move backwards: {delta!r}", reason="clock_reversed")
        self._now = self._now + delta
        return self._now

    def set_to(self, ts: datetime) -> datetime:
        """Jump to an explicit instant. Refuses naive input and backwards jumps."""
        target = to_ist(ts)
        if target < self._now:
            raise ClockError(
                f"SimClock cannot jump backwards: {self._now.isoformat()} -> {target.isoformat()}",
                reason="clock_reversed",
            )
        self._now = target
        return self._now

    def __repr__(self) -> str:
        return f"SimClock(now={self._now.isoformat()})"


def ist_at(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0
) -> datetime:
    """Build an IST-aware datetime. Convenience for tests and the spec corpus."""
    return datetime(year, month, day, hour, minute, second, tzinfo=IST)
