"""I5 / defect A2 — stops evaluate on 5m CLOSE, never on ticks."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from itertools import pairwise

import pytest

from algoframework.core.clock import ist_at
from algoframework.core.contracts import Candle, Fill, Instrument
from algoframework.core.errors import DataError
from algoframework.execution.position_manager import PositionManager
from algoframework.execution.stop_evaluator import (
    BarCloseStream,
    StopEvaluator,
    TrailState,
    effective_stop,
    update_trail,
)

T0 = ist_at(2026, 8, 31, 10, 15)
INST = Instrument(
    security_id="46991",
    symbol="X",
    underlying="NIFTY",
    exchange_segment="NSE_FNO",
    instrument_type="OPTIDX",
    lot_size=65,
    tick_size=0.05,
)


class FakeBars:
    """A minimal BarCloseStream. Yields CLOSED bars, and nothing else."""

    timeframe = "5m"

    def __init__(self, bars: tuple[Candle, ...]) -> None:
        self._bars = bars

    def closed_bars(self) -> Iterator[Candle]:
        yield from self._bars


class TickStream:
    """Deliberately tick-shaped. Must not be accepted."""

    timeframe = "tick"

    def ticks(self) -> Iterator[float]:
        yield 100.0


def bar(close: float, low: float | None = None, i: int = 0) -> Candle:
    t = T0 + timedelta(minutes=5 * i)
    return Candle(
        ts_open=t,
        ts_close=t + timedelta(minutes=5),
        open=close,
        high=close + 1,
        low=close if low is None else low,
        close=close,
        volume=1000,
    )


def position(qty: int = 130, avg: float = 100.0):  # type: ignore[no-untyped-def]
    fills = (Fill("F1", "O1", INST, "BUY", qty, avg, T0, "s"),)
    return PositionManager.from_fills(fills)


# --- A2: the type IS the enforcement --------------------------------------


def test_the_evaluator_takes_a_bar_stream_not_an_event_bus() -> None:
    """GUARDRAILS.md I5: "wiring it to ticks is a type error"."""
    assert isinstance(FakeBars(()), BarCloseStream)
    assert not isinstance(TickStream(), BarCloseStream)
    with pytest.raises(DataError, match="BarCloseStream"):
        StopEvaluator(TickStream())  # type: ignore[arg-type]


def test_the_evaluator_has_no_tick_surface() -> None:
    surface = [n for n in dir(StopEvaluator) if not n.startswith("_")]
    assert not any("tick" in n.lower() for n in surface), surface


def test_a_wick_through_the_level_is_not_a_breach() -> None:
    """The stop-hunt guard, stated as a test.

    The bar trades to 90 intrabar but CLOSES at 105. A tick-evaluated stop
    exits; a close-evaluated one does not.
    """
    evaluator = StopEvaluator(FakeBars((bar(close=105.0, low=90.0),)))
    assert evaluator.evaluate(structural_sl=100.0, trail=TrailState()) is None


def test_a_close_through_the_level_is_a_breach() -> None:
    evaluator = StopEvaluator(FakeBars((bar(close=99.0),)))
    verdict = evaluator.evaluate(structural_sl=100.0, trail=TrailState())
    assert verdict is not None and verdict.breached
    assert verdict.close == 99.0 and verdict.level == 100.0


# --- trail ----------------------------------------------------------------


def test_trail_is_monotonic() -> None:
    """PLAN.md Phase 4: "Trail monotonic"."""
    pos = position()
    assert pos is not None

    def ladder(peak: float) -> float:
        """Placeholder. A strategy's real giveback ladder is supplied, not set here."""
        return peak * 0.6

    trail = TrailState()
    stops: list[float] = []
    for mark in (110.0, 120.0, 112.0, 105.0, 130.0):
        trail = update_trail(trail, pos, mark=mark, ladder=ladder)
        assert trail.stop_price is not None, "this ladder locks in from the first mark"
        stops.append(trail.stop_price)

    assert all(b >= a for a, b in pairwise(stops)), stops
    # And specifically: the stop does NOT fall back when the mark does.
    assert stops[2] == stops[1] and stops[3] == stops[1]


def test_booking_does_not_move_the_stop() -> None:
    """the strategy spec — the reason ref_qty exists.

    Converting rupees to price with CURRENT qty would double the stop's price
    move when half the position is booked. ref_qty is the largest size ever
    held, so it does not.
    """

    def ladder(peak: float) -> float:
        return peak * 0.6

    opened = position(qty=130)
    assert opened is not None
    trail = update_trail(TrailState(), opened, mark=120.0, ladder=ladder)
    before = trail.stop_price

    booked = PositionManager.from_fills(
        (
            Fill("F1", "O1", INST, "BUY", 130, 100.0, T0, "s"),
            Fill("F2", "O1", INST, "SELL", 65, 120.0, T0 + timedelta(minutes=1), "s"),
        )
    )
    assert booked is not None and booked.ref_qty == 130 and booked.qty == 65
    after = update_trail(trail, booked, mark=120.0, ladder=ladder)
    assert after.stop_price == before


def test_effective_stop_is_the_max_of_structural_and_trail() -> None:
    """the strategy spec."""
    assert effective_stop(78.0, TrailState()) == 78.0
    assert effective_stop(78.0, TrailState(stop_price=111.54)) == 111.54
    assert effective_stop(120.0, TrailState(stop_price=111.54)) == 120.0


def test_a_ladder_that_locks_nothing_leaves_no_stop() -> None:
    """Below the first rung there is no trail, and None is not 0.0."""
    pos = position()
    assert pos is not None
    trail = update_trail(TrailState(), pos, mark=101.0, ladder=lambda peak: 0.0)
    assert trail.stop_price is None
    assert trail.peak_profit > 0


def test_ladder_is_injected_not_hardcoded() -> None:
    """A strategy's giveback ladder is supplied by the strategy, not the framework.

    The framework supplies the mechanism; the ladder is a parameter. This
    asserts no strategy constant leaked into the framework.
    """
    import inspect

    from algoframework.execution import stop_evaluator

    source = inspect.getsource(stop_evaluator)
    for strategy_constant in ("111.54", "130.77", "134.00", "2600", "5200"):
        assert strategy_constant not in source, (
            f"strategy constant {strategy_constant} leaked into the framework"
        )
