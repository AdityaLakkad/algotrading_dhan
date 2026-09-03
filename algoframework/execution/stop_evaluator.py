"""Stops, evaluated on 5m CLOSE. Never on ticks.

GUARDRAILS.md **I5**, and ARCHITECTURE.md section 8 defect **A2** — the previous
build evaluated stops on ticks, which is the stop-hunt failure: a one-tick wick
through your level takes you out of a position that the bar then closes above.

**Enforced by type, not by discipline.** `StopEvaluator.__init__` accepts a
`BarCloseStream`. It is never given an event bus, a tick queue or a broker, so
there is nothing to subscribe to a tick with. Wiring it to ticks is a type
error, which is why this closes A2 permanently rather than fixing it once.

The trail is a *mechanism* here, not a policy: it takes a giveback function
supplied by the strategy or config. A strategy's specific ladder is not
(docs/FINDINGS.md F-011) and is deliberately not baked in.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

from algoframework.core.contracts import Candle, Position
from algoframework.core.errors import DataError


@runtime_checkable
class BarCloseStream(Protocol):
    """A source of CLOSED bars. The only thing the evaluator may consume.

    Deliberately narrow: it yields `Candle`, which by construction is only ever
    a closed bar (I3). There is no method here that could deliver a tick.
    """

    timeframe: str

    def closed_bars(self) -> Iterator[Candle]: ...


#: peak profit in rupees -> profit to lock in rupees.
#: A strategy's giveback ladder is supplied, not defined here.
GivebackLadder = Callable[[float], float]


@dataclass(frozen=True, slots=True)
class TrailState:
    """A monotonic trailing stop, stored as a PRICE.

    the strategy spec: the rupee<->price conversion is pinned to
    `ref_qty`, the largest size ever held, **so booking never moves the stop**.
    If the conversion used current quantity, taking half off the table would
    halve the rupee value of the same price and the stop would jump.
    """

    #: Highest profit seen, in rupees, on ref_qty.
    peak_profit: float = 0.0
    #: The trail, as a price. None until the ladder first locks something in.
    stop_price: float | None = None

    def advanced(self, *, new_stop: float | None, new_peak: float) -> TrailState:
        """Monotonic: the stop never moves down, the peak never moves back."""
        if new_stop is not None and self.stop_price is not None:
            new_stop = max(new_stop, self.stop_price)
        elif new_stop is None:
            new_stop = self.stop_price
        return TrailState(peak_profit=max(new_peak, self.peak_profit), stop_price=new_stop)


def update_trail(
    trail: TrailState,
    position: Position,
    *,
    mark: float,
    ladder: GivebackLadder,
) -> TrailState:
    """Advance the trail from a closed-bar mark. Monotonic by construction.

    `ref_qty` (not `qty`) converts rupees to price, per section 28.3.
    """
    if position.ref_qty <= 0:
        raise DataError("position has no ref_qty", reason="trail_no_ref_qty")

    profit_rupees = (mark - position.avg_price) * position.ref_qty
    peak = max(trail.peak_profit, profit_rupees)

    locked_rupees = ladder(peak)
    if locked_rupees <= 0:
        return trail.advanced(new_stop=None, new_peak=peak)

    stop_price = position.avg_price + locked_rupees / position.ref_qty
    return trail.advanced(new_stop=stop_price, new_peak=peak)


def effective_stop(structural_sl: float, trail: TrailState) -> float:
    """`max(structural backup SL, trail SL)`. the strategy spec."""
    if trail.stop_price is None:
        return structural_sl
    return max(structural_sl, trail.stop_price)


@dataclass(frozen=True, slots=True)
class StopVerdict:
    breached: bool
    level: float
    close: float
    at: datetime | None = None
    label: str = ""


class StopEvaluator:
    """Evaluates stops against CLOSED bars only.

    Takes a `BarCloseStream`. Handing it anything tick-shaped does not
    type-check, which is the point.
    """

    def __init__(self, bars: BarCloseStream) -> None:
        if not isinstance(bars, BarCloseStream):
            raise DataError(
                f"StopEvaluator requires a BarCloseStream, got {type(bars).__name__}. "
                "Stops evaluate on 5m CLOSE, never on ticks (GUARDRAILS.md I5).",
                reason="stop_not_bar_stream",
            )
        self._bars = bars

    @property
    def timeframe(self) -> str:
        return self._bars.timeframe

    def evaluate(
        self, *, structural_sl: float, trail: TrailState, is_long: bool = True
    ) -> StopVerdict | None:
        """Check every closed bar since the last call. None if untouched.

        Compares the bar's CLOSE, never its low or high. A wick through the
        level is not a breach -- that is the entire stop-hunt guard.
        """
        level = effective_stop(structural_sl, trail)
        for bar in self._bars.closed_bars():
            breached = bar.close <= level if is_long else bar.close >= level
            if breached:
                return StopVerdict(
                    breached=True,
                    level=level,
                    close=bar.close,
                    at=bar.ts_close,
                    label="trail" if trail.stop_price == level else "structural",
                )
        return None
