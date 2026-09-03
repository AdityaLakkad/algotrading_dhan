"""Rate limiting for broker endpoints.

The option chain endpoint is capped at **1 request / 3 s**. That is a broker
constraint, not a courtesy: exceeding it earns a 429, and a retry loop against
a 429 is how you turn a slow morning into a reject storm and breach the OPS
limit (GUARDRAILS.md section 2 rule 12).

Clock-injected, so the rate-limit test is deterministic rather than a
`sleep`-driven guess (PLAN.md Phase 1 acceptance: "fake-clock rate-limit test").
"""

from __future__ import annotations

from datetime import datetime, timedelta

from algoframework.core.clock import Clock


class MinIntervalThrottle:
    """Enforces a minimum gap between calls.

    Deliberately a *blocking* throttle rather than a token bucket: for a poll
    loop the correct behaviour when you are early is to wait, not to fail. The
    OPS limiter on the order path is the opposite -- there, refusing is correct
    -- which is why they are separate classes rather than one configurable one.
    """

    def __init__(self, min_interval: timedelta, *, clock: Clock) -> None:
        if min_interval < timedelta(0):
            raise ValueError("min_interval cannot be negative")
        self._min_interval = min_interval
        self._clock = clock
        self._last_call: datetime | None = None

    def time_until_ready(self) -> timedelta:
        """How long a caller must wait. Zero when ready now."""
        if self._last_call is None:
            return timedelta(0)
        elapsed = self._clock.now() - self._last_call
        remaining = self._min_interval - elapsed
        return remaining if remaining > timedelta(0) else timedelta(0)

    def ready(self) -> bool:
        return self.time_until_ready() == timedelta(0)

    def record_call(self) -> None:
        """Mark a call as made. Call this BEFORE the request, not after.

        Stamping after means a 20-second request only starts its 3-second
        cooldown once it returns, so a slow endpoint silently permits a faster
        call rate than configured -- the opposite of what a limiter is for.
        """
        self._last_call = self._clock.now()

    @property
    def last_call(self) -> datetime | None:
        return self._last_call
