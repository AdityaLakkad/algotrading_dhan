"""F-119: aligned scans land on the wall-clock 5m grid, however long a scan takes.

2026-09-30 drifted 09:16:08 -> 09:20:48 -> ... -> 10:40:13 because the loop slept
a fixed 280s after each scan. These pin the replacement: poll at 09:20:00,
09:25:00, ... skip (never double up) a boundary a slow scan ran past, and flag a
scan that read the 5m series before Dhan opened the new bar.
"""

from __future__ import annotations

import io
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from algoframework.cli.run_paper import (
    _log_scan_timing,
    bar_race,
    next_scan_boundary,
    snapshots_from_rest,
)
from algoframework.core.clock import IST, SimClock
from algoframework.core.contracts import Candle, MarketMode, Snapshot, SourceCapabilities
from algoframework.observability.logging import configure

FIVE = timedelta(minutes=5)


def _at(h: int, m: int, s: int = 0, us: int = 0) -> datetime:
    return datetime(2026, 9, 30, h, m, s, us, tzinfo=IST)


# --------------------------------------------------------------------------
# next_scan_boundary
# --------------------------------------------------------------------------


def test_boundary_rounds_up_to_the_next_five_minutes() -> None:
    assert next_scan_boundary(_at(9, 16, 5), FIVE) == _at(9, 20)
    assert next_scan_boundary(_at(9, 24, 59, 999_999), FIVE) == _at(9, 25)


def test_boundary_is_strictly_after_now() -> None:
    """A scan finishing exactly on 09:20:00 waits for 09:25, not 09:20 again."""
    assert next_scan_boundary(_at(9, 20), FIVE) == _at(9, 25)


def test_boundary_converts_utc_input_to_the_ist_grid() -> None:
    utc_0346 = _at(9, 16).astimezone(UTC)
    assert next_scan_boundary(utc_0346, FIVE) == _at(9, 20)


def test_boundary_refuses_a_non_positive_interval() -> None:
    with pytest.raises(ValueError):
        next_scan_boundary(_at(9, 16), timedelta(0))


# --------------------------------------------------------------------------
# snapshots_from_rest(align_every=...)
# --------------------------------------------------------------------------


class _Throttle:
    def time_until_ready(self) -> timedelta:
        return timedelta(0)


@dataclass
class _Chain:
    ts_receive: datetime
    spot: float = 22_700.0
    quotes: dict[Any, Any] = field(default_factory=dict)
    greeks: dict[Any, Any] = field(default_factory=dict)


class _Source:
    name = "fake"

    def __init__(self, clock: SimClock, read_seconds: float) -> None:
        self.chain_throttle = _Throttle()
        self._clock = clock
        self._read = timedelta(seconds=read_seconds)

    def chain(self, *_a: Any, **_k: Any) -> _Chain:
        self._clock.advance(self._read)
        return _Chain(ts_receive=self._clock.now())


def _run(clock: SimClock, scan_seconds: list[float], iterations: int) -> list[datetime | None]:
    slept: list[float] = []

    def sleep(s: float) -> None:
        slept.append(s)
        clock.advance(timedelta(seconds=s))

    gen = snapshots_from_rest(
        _Source(clock, read_seconds=0.4),  # type: ignore[arg-type]
        underlying="NIFTY",
        expiry=_at(0, 0).date(),
        clock=clock,  # type: ignore[arg-type]
        caps=SourceCapabilities(name="fake", granularity=timedelta(seconds=3), fields={}),
        interval_seconds=0.0,
        max_iterations=iterations,
        align_every=FIVE,
        sleep=sleep,
    )
    scheduled: list[datetime | None] = []
    for i, (snap, _ov, _gr, when) in enumerate(gen):
        scheduled.append(when)
        assert when is not None
        assert snap.ts - when == timedelta(seconds=0.4)  # polled AT the boundary
        clock.advance(timedelta(seconds=scan_seconds[i]))  # the scan's own work
    return scheduled


def test_aligned_polls_land_on_the_grid_whatever_the_scan_takes() -> None:
    clock = SimClock(_at(9, 16, 5))
    got = _run(clock, scan_seconds=[3.0, 47.0, 0.2, 120.0], iterations=4)
    assert got == [_at(9, 20), _at(9, 25), _at(9, 30), _at(9, 35)]


def test_a_scan_that_overruns_skips_the_boundary_and_says_so() -> None:
    buf = io.StringIO()
    configure(stream=buf)
    clock = SimClock(_at(9, 16, 5))
    got = _run(clock, scan_seconds=[330.0, 1.0], iterations=2)
    # 09:20 scan ran to 09:25:30 -> 09:25 is skipped, next is 09:30, not 09:25:30.
    assert got == [_at(9, 20), _at(9, 30)]
    lines = [json.loads(x) for x in buf.getvalue().splitlines()]
    over = [x for x in lines if x["event"] == "scan overran boundary"]
    assert len(over) == 1 and over[0]["boundaries_skipped"] == 1


# --------------------------------------------------------------------------
# bar_race + the timing line
# --------------------------------------------------------------------------


def _bar(open_at: datetime) -> Candle:
    return Candle(
        ts_open=open_at,
        ts_close=open_at + FIVE,
        open=1.0,
        high=1.0,
        low=1.0,
        close=1.0,
        volume=0,
    )


def test_bar_race_false_when_dhan_already_opened_the_new_bar() -> None:
    assert bar_race((_bar(_at(9, 15)), _bar(_at(9, 20))), _at(9, 20)) is False


def test_bar_race_true_when_the_last_bar_is_the_one_that_just_closed() -> None:
    assert bar_race((_bar(_at(9, 10)), _bar(_at(9, 15))), _at(9, 20)) is True


def test_bar_race_unknown_without_candles() -> None:
    assert bar_race((), _at(9, 20)) is None


def _snap(ts: datetime, candles: tuple[Candle, ...]) -> Snapshot:
    return Snapshot(
        underlying="NIFTY",
        spot=22_700.0,
        vix=None,
        chain={},
        candles={"5m": candles} if candles else {},
        market_mode=MarketMode.NORMAL,
        ts=ts,
        source_caps=SourceCapabilities(name="fake", granularity=FIVE, fields={}),
    )


def test_scan_timing_line_reports_lag_duration_and_race() -> None:
    buf = io.StringIO()
    configure(stream=buf)
    snap = _snap(_at(9, 20, 0, 400_000), (_bar(_at(9, 10)), _bar(_at(9, 15))))
    _log_scan_timing(snap, _at(9, 20), _at(9, 20, 4, 250_000))
    line = json.loads(buf.getvalue().strip().splitlines()[-1])
    assert line["event"] == "scan timing"
    assert line["level"] == "warning"  # the race is loud
    assert line["chain_ready_ms"] == 400
    assert line["duration_ms"] == 4250
    assert line["bar_race"] is True


def test_scan_timing_race_is_null_not_false_without_candles() -> None:
    buf = io.StringIO()
    configure(stream=buf)
    _log_scan_timing(_snap(_at(9, 20, 1), ()), _at(9, 20), _at(9, 20, 2))
    line = json.loads(buf.getvalue().strip().splitlines()[-1])
    assert line["bar_race"] is None and line["level"] == "info"
