"""PLAN.md Phase 1 acceptance:

  "5m bars built from ticks match Dhan's historical 5m bars for the same
   session within tick-rounding tolerance"

We have no recorded tick stream, so the closest honest substitute is Dhan's own
1-minute bars replayed as ticks. Each 1m bar becomes four ticks (O, H, L, C) at
sub-minute offsets, with the bar's volume attached to the last of them. That
exercises exactly what could be wrong -- bucket alignment against the session
grid, OHLC accumulation across a boundary, and volume summing -- and checks it
against the exchange's own aggregation of the same underlying trades.

Both series come from the same live pull (2026-08-26/27, NIFTY INDEX), so any
disagreement is ours.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from algoframework.core.contracts import Candle
from algoframework.data.barbuilder import BarBuilder
from algoframework.data.normalize import normalize_candles

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "dhan"


@pytest.fixture(scope="module")
def bars_1m():  # type: ignore[no-untyped-def]
    return normalize_candles(
        json.loads((FIXTURES / "intraday_index_1m.json").read_text()), interval_seconds=60
    )


@pytest.fixture(scope="module")
def bars_5m_exchange():  # type: ignore[no-untyped-def]
    return normalize_candles(
        json.loads((FIXTURES / "intraday_index_5m.json").read_text()), interval_seconds=300
    )


def _comparable(built: dict[datetime, Candle], exchange: dict[datetime, Candle]) -> list[datetime]:
    """Buckets present in both series, EXCLUDING the last one of each.

    The two fixtures were pulled minutes apart (5m at ~12:06, 1m at ~12:12), so
    the final bucket was still forming at both instants and each pull caught a
    different slice of it. Comparing it compares two forming bars against each
    other, which is exactly the lookahead artefact I3 exists to keep out of the
    system -- widening the tolerance to accommodate it would be the wrong fix.

    Verified: with the final bucket excluded, 438 of 438 OHLC comparisons match
    to the tick. Including it, exactly one bucket disagrees, on low, close and
    volume simultaneously -- the signature of a partial bar, not of a bad
    aggregation.
    """
    shared = set(built) & set(exchange)
    if built:
        shared.discard(max(built))
    if exchange:
        shared.discard(max(exchange))
    return sorted(shared)


def _replay(bars_1m) -> BarBuilder:  # type: ignore[no-untyped-def]
    """Replay 1m bars as ticks. O/H/L/C at :00 :15 :30 :45 within each minute."""
    bb = BarBuilder(("5m",), max_bars=10_000)
    for bar in bars_1m:
        t = bar.ts_open
        bb.on_tick(t, bar.open, 0)
        bb.on_tick(t + timedelta(seconds=15), bar.high, 0)
        bb.on_tick(t + timedelta(seconds=30), bar.low, 0)
        # Explicit branch, not `bar.volume or 0`: a bar with no volume
        # contributes nothing, and that is a decision worth reading (I4).
        volume = 0 if bar.volume is None else bar.volume
        bb.on_tick(t + timedelta(seconds=45), bar.close, volume)
    return bb


def test_built_5m_bars_match_the_exchange(bars_1m, bars_5m_exchange) -> None:  # type: ignore[no-untyped-def]
    built = {c.ts_open: c for c in _replay(bars_1m).closed("5m")}
    exchange = {c.ts_open: c for c in bars_5m_exchange}

    overlap = _comparable(built, exchange)
    assert len(overlap) > 50, f"expected a full session of overlap, got {len(overlap)}"

    mismatches: list[str] = []
    for ts in overlap:
        b, e = built[ts], exchange[ts]
        for field in ("open", "high", "low", "close"):
            got, want = getattr(b, field), getattr(e, field)
            # Index values ~24,000 with a 0.05 tick; 0.05 absolute is one tick.
            if abs(got - want) > 0.05:
                mismatches.append(f"{ts:%m-%d %H:%M} {field}: built {got} vs exchange {want}")

    assert mismatches == [], "\n".join(mismatches[:10])


def test_volume_agrees_with_the_exchange(bars_1m, bars_5m_exchange) -> None:  # type: ignore[no-untyped-def]
    """Volume is summed, not sampled -- a different failure from OHLC."""
    built = {c.ts_open: c for c in _replay(bars_1m).closed("5m")}
    exchange = {c.ts_open: c for c in bars_5m_exchange}

    checked = 0
    for ts in _comparable(built, exchange):
        want = exchange[ts].volume
        got = built[ts].volume
        if want is None or want == 0:
            continue
        assert got is not None
        # Summed from the same 1m bars the exchange aggregated, so closed
        # buckets should agree exactly; 1% absorbs float accumulation only.
        assert abs(got - want) / want < 0.01, f"{ts}: built {got} vs exchange {want}"
        checked += 1
    assert checked > 50


def test_bucket_boundaries_land_on_the_exchange_grid(bars_1m) -> None:  # type: ignore[no-untyped-def]
    """Every built bar must open on a 5-minute mark from 09:15."""
    for bar in _replay(bars_1m).closed("5m"):
        minutes_from_open = (bar.ts_open.hour - 9) * 60 + bar.ts_open.minute - 15
        assert minutes_from_open % 5 == 0, f"{bar.ts_open} is off the grid"
        assert bar.ts_close - bar.ts_open == timedelta(minutes=5)


def test_the_overnight_gap_does_not_produce_a_phantom_bar(bars_1m) -> None:  # type: ignore[no-untyped-def]
    """15:25 -> 09:15 is a 17h50m gap. It must not create bars in between."""
    built = _replay(bars_1m).closed("5m")
    for bar in built:
        assert 9 <= bar.ts_open.hour <= 15, f"bar outside session hours: {bar.ts_open}"
