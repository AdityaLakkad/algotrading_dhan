"""RollingMeans: trailing time-windowed spot means and their crossover."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from algoframework.core.clock import ist_at
from algoframework.features.rolling import (
    DEATH_CROSS,
    FAST_ABOVE,
    FAST_BELOW,
    GOLDEN_CROSS,
    RollingMeans,
)

T0 = ist_at(2026, 9, 3, 10, 0, 0)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def test_construction_rejects_a_fast_window_not_shorter_than_slow() -> None:
    with pytest.raises(ValueError, match="shorter"):
        RollingMeans(fast_seconds=20, slow_seconds=14)
    with pytest.raises(ValueError, match="shorter"):
        RollingMeans(fast_seconds=14, slow_seconds=14)
    with pytest.raises(ValueError, match="positive"):
        RollingMeans(fast_seconds=0, slow_seconds=10)


def test_means_are_none_until_the_window_is_covered() -> None:
    rm = RollingMeans(fast_seconds=14, slow_seconds=20)

    rm.observe(at(0), 100.0)
    assert rm.last_fast is None and rm.last_slow is None and rm.last_signal is None

    # One more sample, but the span is 3s of a 14s window -- not covered.
    rm.observe(at(3), 101.0)
    assert rm.last_fast is None

    # Span now 12s: past 0.6 * 14 = 8.4s, so the fast mean is available.
    rm.observe(at(12), 102.0)
    assert rm.last_fast == pytest.approx((100.0 + 101.0 + 102.0) / 3)
    # 12s is below 0.6 * 20 = 12s? exactly 12 -> not < 12, so slow is available too.
    assert rm.last_slow == pytest.approx((100.0 + 101.0 + 102.0) / 3)


def test_a_single_sample_in_the_window_is_not_a_mean() -> None:
    rm = RollingMeans(fast_seconds=14, slow_seconds=20)
    rm.observe(at(0), 100.0)
    # 30s later: the first sample has aged out of the 20s window entirely.
    rm.observe(at(30), 200.0)
    assert rm.last_fast is None and rm.last_slow is None


def test_old_samples_are_pruned_to_the_slow_window() -> None:
    rm = RollingMeans(fast_seconds=14, slow_seconds=20)
    for i in range(0, 40, 2):
        rm.observe(at(i), 100.0 + i)
    # Newest ts is 38. Only samples with ts >= 18 survive (38 - 20).
    kept = [spot for (_t, spot) in rm._samples]
    assert min(kept) == pytest.approx(100.0 + 18)
    assert max(kept) == pytest.approx(100.0 + 38)


def test_non_positive_and_out_of_order_spots_are_ignored() -> None:
    rm = RollingMeans(fast_seconds=14, slow_seconds=20)
    rm.observe(at(0), 100.0)
    rm.observe(at(5), 101.0)
    rm.observe(at(6), 0.0)  # bad print
    rm.observe(at(7), -5.0)  # bad print
    rm.observe(at(3), 999.0)  # out of order: earlier than the last kept sample
    assert [spot for (_t, spot) in rm._samples] == [100.0, 101.0]


def _warm(
    rm: RollingMeans, base: float, *, start: float = 0.0, step: float = 3.0, n: int = 8
) -> None:
    """Feed n flat samples so both windows are covered before the interesting part."""
    for k in range(n):
        rm.observe(at(start + k * step), base)


def test_golden_cross_is_edge_triggered() -> None:
    rm = RollingMeans(fast_seconds=14, slow_seconds=20)
    # Warm flat at 100 for 21s -> fast == slow, fast is not above.
    _warm(rm, 100.0, n=8)  # ts 0..21
    assert rm.last_signal == FAST_BELOW  # fast (100) not > slow (100)

    # Ramp the recent prints up: the fast mean lifts above the slow mean.
    signals = []
    for t in (24, 27, 30, 33, 36):
        rm.observe(at(t), 130.0)
        signals.append(rm.last_signal)

    assert GOLDEN_CROSS in signals, signals
    # The cross fires exactly once; later snapshots read fast_above.
    assert signals.count(GOLDEN_CROSS) == 1
    assert signals[-1] == FAST_ABOVE


def test_death_cross_fires_when_fast_drops_below_slow() -> None:
    rm = RollingMeans(fast_seconds=14, slow_seconds=20)
    # Warm with a rising series so fast sits above slow.
    for k in range(10):
        rm.observe(at(k * 3), 100.0 + k * 5)
    assert rm.last_signal in (FAST_ABOVE, GOLDEN_CROSS)

    # Collapse the recent prints below the slow mean.
    seen = []
    for j in range(1, 6):
        rm.observe(at(30 + j * 3), 90.0)
        seen.append(rm.last_signal)
    assert DEATH_CROSS in seen, seen
    assert seen.count(DEATH_CROSS) == 1


def test_signal_resets_if_a_mean_goes_unavailable_again() -> None:
    rm = RollingMeans(fast_seconds=14, slow_seconds=20)
    for k in range(10):
        rm.observe(at(k * 3), 100.0 + k)
    warmed = rm.last_signal
    assert warmed in (FAST_ABOVE, FAST_BELOW, GOLDEN_CROSS, DEATH_CROSS)

    # A long gap ages every sample out; the next single sample cannot form a mean.
    rm.observe(at(500), 250.0)
    assert rm.last_fast is None
    assert rm.last_slow is None
    assert rm.last_signal is None

    # Re-warming flat must not emit a spurious cross -- the tracker reset.
    for k in range(8):
        rm.observe(at(503 + k * 3), 260.0)
    assert rm.last_signal in (FAST_ABOVE, FAST_BELOW)
