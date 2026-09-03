"""Liveness, feed staleness and alerting.

PLAN.md Phase 5 acceptance: "**Heartbeat alert within 60s of feed loss.**"

The failure this exists for is not "crashed" -- a crash is loud. It is
"running, producing plausible output, quietly wrong": a feed that stopped
delivering while the socket stayed open, so every scan reuses the same stale
chain and the cards look fine.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from algoframework.core.clock import Clock
from algoframework.observability.alerts import Alerter, Severity

#: PLAN.md Phase 5: alert within 60s of feed loss.
FEED_LOSS_ALERT_AFTER = timedelta(seconds=60)
#: How often a heartbeat row is written, for post-hoc liveness reconstruction.
HEARTBEAT_INTERVAL = timedelta(seconds=30)


@dataclass(frozen=True, slots=True)
class HeartbeatState:
    last_tick_at: datetime | None
    last_beat_at: datetime | None
    alerted_feed_loss: bool = False


@dataclass(frozen=True, slots=True)
class HeartbeatResult:
    state: HeartbeatState
    feed_age: timedelta | None
    should_write_row: bool
    feed_lost: bool


class Heartbeat:
    """Tracks feed liveness and raises exactly one alert per outage.

    One alert per outage, not one per loop: a heartbeat that alerts every
    iteration is a heartbeat whose alerts get muted, and a muted alert is worse
    than none because it looks like coverage.
    """

    def __init__(
        self,
        *,
        clock: Clock,
        alerter: Alerter,
        alert_after: timedelta = FEED_LOSS_ALERT_AFTER,
        beat_interval: timedelta = HEARTBEAT_INTERVAL,
    ) -> None:
        self._clock = clock
        self._alerter = alerter
        self._alert_after = alert_after
        self._beat_interval = beat_interval
        self._state = HeartbeatState(last_tick_at=None, last_beat_at=None)

    @property
    def state(self) -> HeartbeatState:
        return self._state

    def record_tick(self, at: datetime) -> None:
        """A tick arrived. Clears any standing feed-loss alert."""
        if self._state.alerted_feed_loss:
            self._alerter.raise_alert(
                Severity.INFO,
                "feed_recovered",
                "feed is delivering again",
                ts=at,
                gap_ended_at=at.isoformat(),
            )
        self._state = HeartbeatState(
            last_tick_at=at, last_beat_at=self._state.last_beat_at, alerted_feed_loss=False
        )

    def check(self) -> HeartbeatResult:
        """Call every loop iteration. Cheap, and the only liveness signal."""
        now = self._clock.now()
        last_tick = self._state.last_tick_at

        feed_age = None if last_tick is None else now - last_tick
        feed_lost = feed_age is not None and feed_age > self._alert_after

        alerted = self._state.alerted_feed_loss
        if feed_lost and not alerted:
            assert feed_age is not None
            self._alerter.raise_alert(
                Severity.CRITICAL,
                "feed_lost",
                f"no tick for {feed_age.total_seconds():.0f}s -- refusing to trade on stale data",
                ts=now,
                feed_age_seconds=feed_age.total_seconds(),
            )
            alerted = True

        last_beat = self._state.last_beat_at
        should_write = last_beat is None or (now - last_beat) >= self._beat_interval

        self._state = HeartbeatState(
            last_tick_at=last_tick,
            last_beat_at=now if should_write else last_beat,
            alerted_feed_loss=alerted,
        )
        return HeartbeatResult(
            state=self._state,
            feed_age=feed_age,
            should_write_row=should_write,
            feed_lost=feed_lost,
        )
