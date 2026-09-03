"""I3 -- the forming bar does not exist.

The API-surface test is the load-bearing one: it constrains the SHAPE of future
code, so the accessor cannot be re-added without a test naming it.
"""

from __future__ import annotations

import re
from datetime import timedelta

import pytest

from algoframework.core.clock import ist_at
from algoframework.core.contracts import Candle
from algoframework.core.errors import DataError
from algoframework.data.barbuilder import BarBuilder

OPEN = ist_at(2026, 8, 27, 9, 15)


def test_public_api_has_no_forming_bar_accessor() -> None:
    """PLAN.md Phase 1 acceptance, verbatim:

    "BarBuilder public API contains nothing matching forming|current|partial|building"
    """
    pattern = re.compile(r"forming|current|partial|building", re.IGNORECASE)
    public = [n for n in dir(BarBuilder) if not n.startswith("_")]
    offenders = [n for n in public if pattern.search(n)]
    assert offenders == [], f"I3 violated by public members: {offenders}"


def test_a_bar_leaves_only_by_closing() -> None:
    """on_tick returns bars that CLOSED. Nothing else emits a Candle."""
    bb = BarBuilder(("1m",))
    assert bb.on_tick(OPEN, 100.0, 10) == {}  # opens a bar
    assert bb.on_tick(OPEN + timedelta(seconds=30), 101.0, 5) == {}  # still forming
    closed = bb.on_tick(OPEN + timedelta(seconds=61), 102.0, 1)  # crosses the boundary
    assert set(closed) == {"1m"}
    bar = closed["1m"]
    assert (bar.open, bar.high, bar.low, bar.close) == (100.0, 101.0, 100.0, 101.0)
    assert bar.volume == 15  # the tick that closed it belongs to the NEXT bar


def test_closed_returns_empty_below_two_bars() -> None:
    """the strategy spec: len < 2 -> []."""
    bb = BarBuilder(("1m",))
    bb.on_tick(OPEN, 100.0)
    assert bb.closed("1m") == ()
    bb.on_tick(OPEN + timedelta(seconds=61), 101.0)
    assert bb.bar_count("1m") == 1
    assert bb.closed("1m") == ()  # one bar is still not enough
    bb.on_tick(OPEN + timedelta(seconds=121), 102.0)
    assert len(bb.closed("1m")) == 2


def test_the_slicing_bug_cannot_recur() -> None:
    """PLAN.md Phase 2 acceptance, brought forward.

    The historical `[:-0]` returned the WHOLE list instead of dropping the last
    element, silently zeroing HV30 every session. `closed()` slices nothing and
    guards explicitly, so there is no index arithmetic to get wrong.
    """
    bb = BarBuilder(("1m",))
    for i in range(8):
        bb.on_tick(OPEN + timedelta(seconds=61 * i), 100.0 + i)
    closed = bb.closed("1m")
    assert len(closed) == bb.bar_count("1m") == 7
    assert all(isinstance(c, Candle) for c in closed)
    # every returned bar has a close strictly in the past relative to the next
    assert [c.ts_open for c in closed] == sorted(c.ts_open for c in closed)


def test_buckets_anchor_to_the_session_open_not_the_first_tick() -> None:
    """A late start must not shift every boundary off the exchange's grid."""
    bb = BarBuilder(("5m",))
    bb.on_tick(ist_at(2026, 8, 27, 10, 17, 30), 100.0)  # mid-bucket start
    bb.on_tick(ist_at(2026, 8, 27, 10, 21, 0), 101.0)  # crosses 10:20
    closed = bb.closed("5m")
    bb.on_tick(ist_at(2026, 8, 27, 10, 26, 0), 102.0)
    first = bb.closed("5m")[0]
    assert first.ts_open == ist_at(2026, 8, 27, 10, 15)  # aligned, not 10:17:30
    assert first.ts_close == ist_at(2026, 8, 27, 10, 20)
    assert closed == () or closed[0].ts_open.minute % 5 == 0


def test_multiple_timeframes_close_independently() -> None:
    bb = BarBuilder(("1m", "5m"))
    for i in range(0, 360, 30):
        closed = bb.on_tick(OPEN + timedelta(seconds=i), 100.0 + i / 100)
        if i == 300:
            assert set(closed) == {"1m", "5m"}  # 09:20 closes both
    assert bb.bar_count("5m") == 1
    assert bb.bar_count("1m") == 5


# --- adversarial: WORKFLOW.md section 8 ----------------------------------


def test_out_of_order_ticks_are_refused() -> None:
    """A replayed tick would reopen a sealed bucket and rewrite history."""
    bb = BarBuilder(("1m",))
    bb.on_tick(OPEN + timedelta(seconds=60), 100.0)
    with pytest.raises(DataError, match="out of order"):
        bb.on_tick(OPEN + timedelta(seconds=30), 99.0)


def test_naive_timestamps_are_refused() -> None:
    from datetime import datetime

    bb = BarBuilder(("1m",))
    with pytest.raises(DataError, match="naive"):
        bb.on_tick(datetime(2026, 8, 27, 9, 15), 100.0)


@pytest.mark.parametrize("price", [0.0, -1.0])
def test_nonpositive_prices_are_refused(price: float) -> None:
    bb = BarBuilder(("1m",))
    with pytest.raises(DataError, match="price"):
        bb.on_tick(OPEN, price)


def test_seeding_after_ticks_is_refused() -> None:
    """Seeding a live builder would splice history under an open bucket."""
    bb = BarBuilder(("5m",))
    bb.on_tick(OPEN, 100.0)
    with pytest.raises(DataError, match="already received ticks"):
        bb.seed("5m", ())


def test_ring_buffer_keeps_the_newest_bars() -> None:
    bb = BarBuilder(("1m",), max_bars=3)
    for i in range(10):
        bb.on_tick(OPEN + timedelta(seconds=61 * i), 100.0 + i)
    assert bb.bar_count("1m") == 3
    assert bb.closed("1m")[-1].ts_open > bb.closed("1m")[0].ts_open


def test_unknown_timeframe_refuses_at_construction_and_at_read() -> None:
    with pytest.raises(DataError, match="unknown timeframes"):
        BarBuilder(("3m",))
    bb = BarBuilder(("1m",))
    with pytest.raises(DataError, match="not built"):
        bb.closed("5m")
