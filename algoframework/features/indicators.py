"""Generic technical indicators: ATR and Supertrend.

Standard, published indicators -- not strategy rules, so docs/FINDINGS.md F-095 does
not apply and nothing here needs an operator ruling. Any strategy may use them.

**Closed bars only.** Every function takes the output of
`features.candles.closed()`, which by construction cannot contain a forming bar
(GUARDRAILS.md I3). Supertrend computed on a forming bar repaints -- the trend
flips and unflips as the bar develops -- which is the single most common way a
backtest of this indicator lies.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from algoframework.core.contracts import Candle
from algoframework.core.errors import DataError


class Trend(Enum):
    UP = "up"
    DOWN = "down"


@dataclass(frozen=True, slots=True)
class SupertrendPoint:
    """One bar's Supertrend state."""

    value: float
    trend: Trend
    upper: float
    lower: float
    #: True when this bar's trend differs from the previous bar's.
    flipped: bool


def true_range(current: Candle, previous: Candle | None) -> float:
    """max(high-low, |high-prev_close|, |low-prev_close|).

    The first bar has no previous close, so its true range is simply its own
    range -- stated rather than defaulted, because using 0.0 there would drag
    the whole ATR series down for `period` bars.
    """
    if previous is None:
        return current.high - current.low
    return max(
        current.high - current.low,
        abs(current.high - previous.close),
        abs(current.low - previous.close),
    )


def atr(bars: tuple[Candle, ...], period: int = 10) -> tuple[float, ...]:
    """Wilder's ATR. Returns one value per bar; the first `period-1` are None-free
    only because they are seeded by a simple mean.

    Wilder smoothing (not a simple moving average) because that is what every
    published Supertrend uses; a plain SMA gives visibly different flips and
    would make this indicator disagree with every chart the operator looks at.
    """
    if period < 1:
        raise DataError(f"ATR period must be >= 1, got {period}", reason="atr_bad_period")
    if len(bars) < period:
        raise DataError(
            f"ATR({period}) needs {period} bars, have {len(bars)}", reason="atr_insufficient_bars"
        )

    ranges = [true_range(bar, bars[i - 1] if i else None) for i, bar in enumerate(bars)]

    out: list[float] = []
    running = sum(ranges[:period]) / period
    for i in range(len(bars)):
        if i < period - 1:
            out.append(sum(ranges[: i + 1]) / (i + 1))  # seed
        elif i == period - 1:
            out.append(running)
        else:
            running = (running * (period - 1) + ranges[i]) / period
            out.append(running)
    return tuple(out)


def supertrend(
    bars: tuple[Candle, ...], *, period: int = 10, multiplier: float = 3.0
) -> tuple[SupertrendPoint, ...]:
    """Supertrend over CLOSED bars.

    The band carry-forward is the part people get wrong, and it is what makes
    the indicator stable: a new upper band is only adopted if it is LOWER than
    the previous one (or the previous close broke above it). Without that, the
    bands jitter with every bar and the trend flips constantly.
    """
    if multiplier <= 0:
        raise DataError(f"multiplier must be positive, got {multiplier}", reason="st_bad_mult")
    atr_series = atr(bars, period)

    points: list[SupertrendPoint] = []
    final_upper = final_lower = 0.0
    trend = Trend.UP

    for i, bar in enumerate(bars):
        mid = (bar.high + bar.low) / 2.0
        basic_upper = mid + multiplier * atr_series[i]
        basic_lower = mid - multiplier * atr_series[i]

        if i == 0:
            final_upper, final_lower = basic_upper, basic_lower
            trend = Trend.UP if bar.close >= basic_lower else Trend.DOWN
            points.append(
                SupertrendPoint(
                    value=final_lower if trend is Trend.UP else final_upper,
                    trend=trend,
                    upper=final_upper,
                    lower=final_lower,
                    flipped=False,
                )
            )
            continue

        prev_close = bars[i - 1].close
        final_upper = (
            basic_upper if (basic_upper < final_upper or prev_close > final_upper) else final_upper
        )
        final_lower = (
            basic_lower if (basic_lower > final_lower or prev_close < final_lower) else final_lower
        )

        previous = points[-1].trend
        if previous is Trend.UP and bar.close < final_lower:
            trend = Trend.DOWN
        elif previous is Trend.DOWN and bar.close > final_upper:
            trend = Trend.UP
        else:
            trend = previous

        points.append(
            SupertrendPoint(
                value=final_lower if trend is Trend.UP else final_upper,
                trend=trend,
                upper=final_upper,
                lower=final_lower,
                flipped=trend is not previous,
            )
        )

    return tuple(points)


def latest_supertrend(
    bars: tuple[Candle, ...], *, period: int = 10, multiplier: float = 3.0
) -> SupertrendPoint | None:
    """The most recent CLOSED bar's Supertrend, or None with too little history.

    None rather than a partial reading: an indicator computed on fewer bars than
    its period is a different indicator, and would flip on noise.
    """
    if len(bars) < period:
        return None
    return supertrend(bars, period=period, multiplier=multiplier)[-1]
