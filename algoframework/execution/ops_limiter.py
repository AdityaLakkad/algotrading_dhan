"""Order-rate limiter. The last gate before the wire.

GUARDRAILS.md section 6: SEBI's retail algo framework caps retail algo order
placement at **fewer than 10 orders/second**. Section 3 runs at half that.
Breaching it is a regulatory issue, not a bug report.

Three windows, all of which must permit the order:

    5 / second      the configured ceiling, half the regulatory limit
    250 / minute    burst protection over a longer window
    7,000 / day     total daily budget

**Refuses, never sleeps.** The chain poller blocks because a late poll is
harmless; an order that arrives three seconds late is a different order at a
different price. So this returns a refusal and the caller decides.

Clock-injected, so the burst test is deterministic rather than a race.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta

from algoframework.core.clock import Clock

#: GUARDRAILS.md section 6. The regulatory ceiling is 10/s; we run at 5.
REGULATORY_CEILING_PER_SECOND = 10


@dataclass(frozen=True, slots=True)
class RateDecision:
    """Whether an order may go, and if not, which window blocked it."""

    allowed: bool
    window: str = ""
    retry_after: timedelta = timedelta(0)

    def __bool__(self) -> bool:
        return self.allowed


class OpsLimiter:
    """Sliding-window counters over second, minute and day."""

    def __init__(
        self,
        *,
        clock: Clock,
        per_second: int = 5,
        per_minute: int = 250,
        per_day: int = 7000,
    ) -> None:
        if per_second >= REGULATORY_CEILING_PER_SECOND:
            raise ValueError(
                f"per_second={per_second} is at or above the SEBI ceiling of "
                f"{REGULATORY_CEILING_PER_SECOND}; GUARDRAILS.md section 3 runs at half"
            )
        self._clock = clock
        self._per_second = per_second
        self._per_minute = per_minute
        self._per_day = per_day
        self._sent: deque[datetime] = deque()
        self._day_count = 0
        self._day: str = ""

    def _prune(self, now: datetime) -> None:
        """Drop timestamps older than the longest sub-day window.

        The window is EXCLUSIVE at its far edge: an order sent at T is inside
        the one-second window at T+0.999 and outside it at T+1.000. An inclusive
        edge would hold budget one tick too long and make the limiter refuse a
        legitimate order forever at a steady send rate.
        """
        cutoff = now - timedelta(minutes=1)
        while self._sent and self._sent[0] <= cutoff:
            self._sent.popleft()

        today = now.strftime("%Y-%m-%d")
        if today != self._day:
            # The daily budget resets on the IST calendar date, not on a rolling
            # 24h window -- the regulator counts trading days.
            self._day = today
            self._day_count = 0

    def check(self) -> RateDecision:
        """Would an order be permitted right now? Does not consume budget."""
        now = self._clock.now()
        self._prune(now)

        if self._day_count >= self._per_day:
            return RateDecision(False, "per_day", timedelta(days=1))

        in_last_minute = len(self._sent)
        if in_last_minute >= self._per_minute:
            oldest = self._sent[0]
            return RateDecision(False, "per_minute", (oldest + timedelta(minutes=1)) - now)

        second_cutoff = now - timedelta(seconds=1)
        in_last_second = sum(1 for ts in reversed(self._sent) if ts > second_cutoff)
        if in_last_second >= self._per_second:
            oldest_in_second = next(ts for ts in self._sent if ts > second_cutoff)
            return RateDecision(
                False, "per_second", (oldest_in_second + timedelta(seconds=1)) - now
            )

        return RateDecision(True)

    def consume(self) -> RateDecision:
        """Check and, if permitted, record the order. Call immediately before the wire."""
        decision = self.check()
        if decision.allowed:
            self._sent.append(self._clock.now())
            self._day_count += 1
        return decision

    @property
    def sent_today(self) -> int:
        return self._day_count

    def snapshot(self) -> dict[str, int]:
        """Current usage, for the heartbeat and metrics."""
        now = self._clock.now()
        self._prune(now)
        second_cutoff = now - timedelta(seconds=1)
        return {
            "last_second": sum(1 for ts in self._sent if ts > second_cutoff),
            "last_minute": len(self._sent),
            "today": self._day_count,
            "limit_second": self._per_second,
            "limit_minute": self._per_minute,
            "limit_day": self._per_day,
        }
