"""Tick aggregation into 1s / 1m / 5m bars.

GUARDRAILS.md **I3 -- the forming bar does not exist.**

This class has no method, property or debug accessor that returns an unclosed
bar. That is not an oversight to be corrected later; it is the entire point.
A bar that has not closed is a number that does not exist yet, and reading one
is the single largest source of lookahead bias in every backtest ever written.
A test asserts the public API contains nothing matching
``forming|current|partial|building``, so the accessor cannot be added back
without the test naming it.

The forming bar *is* held internally -- it has to be, to accumulate ticks -- but
it leaves this object only by being closed. ``on_tick`` returns the bars that
CLOSED as a result of that tick, which is the only moment a bar becomes real.

the strategy spec additionally requires ``closed()`` to return ``[]``
when fewer than two bars exist: the historical ``[:-0]`` slicing bug silently
zeroed HV30 for every session, and an explicit guard plus an explicit slice is
what makes it unable to recur.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from algoframework.core.contracts import Candle
from algoframework.core.errors import DataError

#: Timeframe name -> seconds. the strategy spec works in 5m; 1s and 1m exist
#: because the WS feed delivers sub-second and the manual's candle features
#: need a ladder.
TIMEFRAMES: dict[str, int] = {"1s": 1, "1m": 60, "5m": 300}

#: IST session open. Bars align to this, not to the first tick received --
#: otherwise a late start silently shifts every bucket boundary and the 5m
#: series stops agreeing with the exchange's own.
SESSION_OPEN = (9, 15)


@dataclass
class _Forming:
    """Internal accumulator. Never returned, never exposed."""

    bucket_start: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int

    def update(self, price: float, volume: int) -> None:
        self.high = max(self.high, price)
        self.low = min(self.low, price)
        self.close = price
        self.volume += volume

    def seal(self, interval: int) -> Candle:
        return Candle(
            ts_open=self.bucket_start,
            ts_close=self.bucket_start + timedelta(seconds=interval),
            open=self.open,
            high=self.high,
            low=self.low,
            close=self.close,
            volume=self.volume,
        )


class BarBuilder:
    """Aggregates ticks into closed bars for one instrument.

    Not thread-safe by design: PLAN.md Phase 1 task 9 puts feed decode in its
    own process with a queue handoff, so one builder is driven by one consumer.
    Adding a lock here would hide a wiring mistake rather than prevent one.
    """

    def __init__(self, timeframes: tuple[str, ...] = ("1m", "5m"), *, max_bars: int = 500) -> None:
        unknown = set(timeframes) - set(TIMEFRAMES)
        if unknown:
            raise DataError(f"unknown timeframes: {sorted(unknown)}", reason="barbuilder_timeframe")
        if max_bars < 2:
            raise DataError("max_bars must be at least 2", reason="barbuilder_max_bars")

        self._timeframes = timeframes
        self._max_bars = max_bars
        self._forming: dict[str, _Forming | None] = dict.fromkeys(timeframes, None)
        self._closed: dict[str, list[Candle]] = {tf: [] for tf in timeframes}
        self._last_ts: datetime | None = None

    # -- ingestion --------------------------------------------------------

    def on_tick(self, ts: datetime, price: float, volume: int = 0) -> dict[str, Candle]:
        """Feed one tick. Returns the bars that CLOSED because of it.

        The return value is the only channel through which a bar leaves this
        object, and a bar only appears in it at the instant it becomes real.

        Out-of-order ticks are refused. A feed that replays or reorders would
        otherwise reopen a sealed bucket and rewrite history that a decision may
        already have been made on (WORKFLOW.md section 8).
        """
        if ts.tzinfo is None:
            raise DataError(f"tick timestamp is naive: {ts!r}", reason="tick_naive_ts")
        if self._last_ts is not None and ts < self._last_ts:
            raise DataError(
                f"tick out of order: {ts.isoformat()} after {self._last_ts.isoformat()}",
                reason="tick_out_of_order",
            )
        if price <= 0:
            raise DataError(f"non-positive tick price: {price}", reason="tick_bad_price")
        self._last_ts = ts

        just_closed: dict[str, Candle] = {}
        for tf in self._timeframes:
            interval = TIMEFRAMES[tf]
            bucket = self._bucket_start(ts, interval)
            forming = self._forming[tf]

            if forming is None:
                self._forming[tf] = _Forming(bucket, price, price, price, price, volume)
                continue

            if bucket > forming.bucket_start:
                # The previous bucket is over. Seal it -- this is the only
                # place a Candle is created.
                sealed = forming.seal(interval)
                self._append(tf, sealed)
                just_closed[tf] = sealed
                self._forming[tf] = _Forming(bucket, price, price, price, price, volume)
            else:
                forming.update(price, volume)

        return just_closed

    def _bucket_start(self, ts: datetime, interval: int) -> datetime:
        """Floor a timestamp to its bucket, anchored to the session open."""
        anchor = ts.replace(hour=SESSION_OPEN[0], minute=SESSION_OPEN[1], second=0, microsecond=0)
        if ts < anchor:
            # Pre-open ticks anchor to the previous day's open so arithmetic
            # stays monotonic; the market gate rejects them anyway.
            anchor -= timedelta(days=1)
        elapsed = int((ts - anchor).total_seconds())
        return anchor + timedelta(seconds=(elapsed // interval) * interval)

    def _append(self, tf: str, candle: Candle) -> None:
        bars = self._closed[tf]
        bars.append(candle)
        if len(bars) > self._max_bars:
            del bars[0 : len(bars) - self._max_bars]

    # -- the ONLY read path -----------------------------------------------

    def closed(self, timeframe: str) -> tuple[Candle, ...]:
        """Closed bars, oldest first.

        the strategy spec: ``len < 2 -> []``. The guard is explicit and
        the slice is explicit, so the ``[:-0]`` bug -- which silently returned
        the whole list instead of dropping the last element, zeroing HV30 for
        every session -- cannot recur.
        """
        if timeframe not in self._closed:
            raise DataError(f"timeframe {timeframe!r} not built", reason="barbuilder_timeframe")
        bars = self._closed[timeframe]
        if len(bars) < 2:
            return ()
        return tuple(bars)

    def timeframes(self) -> tuple[str, ...]:
        return self._timeframes

    def bar_count(self, timeframe: str) -> int:
        """How many CLOSED bars exist. Deliberately not a bar accessor."""
        if timeframe not in self._closed:
            raise DataError(f"timeframe {timeframe!r} not built", reason="barbuilder_timeframe")
        return len(self._closed[timeframe])

    def seed(self, timeframe: str, candles: tuple[Candle, ...]) -> None:
        """Preload historical closed bars.

        Needed because the session starts at 09:15 with no history, while HV30
        and ``vol_velocity`` need bars that closed before the process began.
        These come from the charts endpoint, which only ever returns closed
        bars -- so this cannot smuggle a forming one in.
        """
        if timeframe not in self._closed:
            raise DataError(f"timeframe {timeframe!r} not built", reason="barbuilder_timeframe")
        if self._forming[timeframe] is not None:
            raise DataError(
                "cannot seed a timeframe that has already received ticks",
                reason="barbuilder_seed_after_tick",
            )
        self._closed[timeframe] = list(candles)[-self._max_bars :]
