"""Trailing time-windowed means of the spot, and their crossover.

`sma_crossover` needs a "14-second average" and a "20-second average" of the
underlying. The framework's `BarBuilder` produces 1s/1m/5m bars, but the REST
paper path (`cli/run_paper.py`) polls the option chain on the 3-second throttle
and carries no candles at all -- so the averages are computed here, from the
`spot` on each polled snapshot, as an incremental feature input.

**This holds state across snapshots. It is framework infrastructure, not a
strategy.** The strategy stays pure: it reads `sma_fast`, `sma_slow` and
`sma_signal` off the `FeatureFrame` and never sees this object. The runner owns
the instance and calls `observe()` once per iteration, before `Session.step`.

**A time window, not a bar count.** `mean(14)` is the mean of every spot
observed in the last 14 seconds -- so its sample count tracks the poll cadence
(≈1 sample / 3s on the REST path) rather than being fixed. Until the window is
covered (`min_coverage` of its span, and at least two samples) the mean is
`None`, which the feature layer reports as unavailable and NAMED rather than
emitting a half-warmed number (GUARDRAILS.md I4).
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta

#: Signal strings exposed as the `sma_signal` feature.
GOLDEN_CROSS = "golden_cross"
DEATH_CROSS = "death_cross"
FAST_ABOVE = "fast_above"
FAST_BELOW = "fast_below"


class RollingMeans:
    """Trailing means of the spot over two windows, plus their crossover.

    ``observe(ts, spot)`` updates the state and recomputes ``last_fast``,
    ``last_slow`` and ``last_signal``. Read those; do not call the internals.
    """

    def __init__(
        self,
        fast_seconds: float,
        slow_seconds: float,
        *,
        min_coverage: float = 0.6,
    ) -> None:
        if fast_seconds <= 0 or slow_seconds <= 0:
            raise ValueError("window lengths must be positive")
        if fast_seconds >= slow_seconds:
            raise ValueError(
                f"fast window ({fast_seconds}s) must be shorter than slow ({slow_seconds}s)"
            )
        if not 0.0 < min_coverage <= 1.0:
            raise ValueError("min_coverage must be in (0, 1]")

        self._fast = float(fast_seconds)
        self._slow = float(slow_seconds)
        self._min_coverage = float(min_coverage)
        #: (ts, spot), oldest first, pruned to the slow window on every observe.
        self._samples: deque[tuple[datetime, float]] = deque()

        self.last_fast: float | None = None
        self.last_slow: float | None = None
        #: One of the module constants, or None while either mean is still warming.
        self.last_signal: str | None = None
        #: Tracks fast>slow across observations so a genuine cross is edge-detected.
        self._prev_fast_above: bool | None = None

    def observe(self, ts: datetime, spot: float) -> None:
        """Record one spot reading and refresh the derived values.

        A non-positive spot is ignored -- it is a bad print, not a price, and
        must not drag the mean (same reasoning as the 999.0 book sentinels).
        Out-of-order timestamps are ignored for the same "do not corrupt the
        series" reason.
        """
        if spot <= 0:
            return
        if self._samples and ts < self._samples[-1][0]:
            return

        self._samples.append((ts, spot))
        cutoff = ts - timedelta(seconds=self._slow)
        while self._samples and self._samples[0][0] < cutoff:
            self._samples.popleft()

        self.last_fast = self._mean(self._fast, ts)
        self.last_slow = self._mean(self._slow, ts)
        self.last_signal = self._signal()

    def _mean(self, window_seconds: float, now: datetime) -> float | None:
        cutoff = now - timedelta(seconds=window_seconds)
        window = [spot for (t, spot) in self._samples if t >= cutoff]
        if len(window) < 2:
            return None
        oldest = next(t for (t, _s) in self._samples if t >= cutoff)
        covered = (now - oldest).total_seconds()
        if covered < window_seconds * self._min_coverage:
            return None
        return sum(window) / len(window)

    def _signal(self) -> str | None:
        fast, slow = self.last_fast, self.last_slow
        if fast is None or slow is None:
            self._prev_fast_above = None
            return None

        fast_above = fast > slow
        prev = self._prev_fast_above
        self._prev_fast_above = fast_above

        if prev is None or prev == fast_above:
            return FAST_ABOVE if fast_above else FAST_BELOW
        return GOLDEN_CROSS if fast_above else DEATH_CROSS
