"""Candle features: closed(), vol_velocity, body_ratio.

PLAN.md Phase 2 task 5. the strategy spec.

**`body_ratio` is NOT implemented and raises.** The manual uses it in two
load-bearing places -- D9's G/R/**N** classification (`body_ratio < 0.30`) and
section 26.1's CANDLE(body) target method (`avg body_ratio < 0.40`) -- and
defines it nowhere. See docs/FINDINGS.md F-012. GUARDRAILS.md section 5 forbids
resolving a silence, so it refuses rather than guessing at
`|close-open|/(high-low)`, which is *probably* right and would be indetectably
wrong if it were not.
"""

from __future__ import annotations

import math
import statistics
from itertools import pairwise

from algoframework.core.contracts import Candle
from algoframework.core.errors import DataError

#: the strategy spec: fewer than 6 closed bars -> 0.0.
VOL_VELOCITY_MIN_BARS = 6
VOL_VELOCITY_LOOKBACK = 5


def closed(bars: tuple[Candle, ...]) -> tuple[Candle, ...]:
    """Closed bars only. ``len < 2 -> ()``.

    the strategy spec. The input is already closed -- `BarBuilder` has
    no way to emit anything else (I3) and the charts endpoint returns only
    closed bars -- so this is the manual's *guard*, not a filter.

    The historical `[:-0]` bug returned the whole list instead of dropping the
    last element, silently zeroing HV30 every session. There is no slice here at
    all, so there is no off-by-one to get wrong.
    """
    if len(bars) < 2:
        return ()
    return bars


def vol_velocity(bars: tuple[Candle, ...]) -> float:
    """``last closed volume / mean(prior 5 closed volumes)``.

    the strategy spec. Guard: fewer than 6 closed bars -> **0.0**.

    That 0.0 is doing real work downstream and is not a placeholder: AT6 fires
    whenever `vv < 1.5`, so an early session automatically refuses to trade live
    until participation can be measured ("the engine will not trade live before
    it can measure participation"). Returning None here would break that.

    Worked (section 3.3): 240,000 / 100,000 = 2.40.
    """
    bars = closed(bars)
    if len(bars) < VOL_VELOCITY_MIN_BARS:
        return 0.0

    last = bars[-1].volume
    prior = [b.volume for b in bars[-(VOL_VELOCITY_LOOKBACK + 1) : -1]]
    if last is None or any(v is None for v in prior) or len(prior) < VOL_VELOCITY_LOOKBACK:
        return 0.0

    mean_prior = sum(v for v in prior if v is not None) / len(prior)
    if mean_prior <= 0:
        # No volume in the lookback: the ratio is undefined, and 0.0 is the
        # manual's own answer for "cannot measure participation".
        return 0.0
    return last / mean_prior


def body_ratio(bar: Candle) -> float:
    """NOT IMPLEMENTED -- the manual never defines this. docs/FINDINGS.md F-012.

    Used by D9 (`< 0.30` -> neutral, regardless of colour) and by section 26.1's
    CANDLE(body) target selection (`avg < 0.40`). Both are load-bearing: the
    first decides whether a bar counts as directional at all, the second decides
    which of three target formulas applies.

    `|close - open| / (high - low)` is the obvious reading, and it is *probably*
    what was meant -- but "probably" is not a specification, the `high == low`
    case has no stated guard, and a wrong reading here would be indetectably
    wrong: it produces a plausible number in [0, 1] either way.
    """
    del bar
    raise NotImplementedError(
        "body_ratio is undefined: no strategy spec has defined it (F-012). "
        "GUARDRAILS.md section 5: a silence in a strategy manual is "
        "the operator's to resolve, not this code's."
    )


def hv30(daily_closes: tuple[float, ...]) -> float:
    """``stdev(log returns of <= 31 closes ending YESTERDAY) * sqrt(252) * 100``.

    the strategy spec. Guard: fewer than 15 closes -> 0.0.

    The caller supplies closes **ending yesterday**; including today would be
    look-ahead, and the manual says so explicitly. This function cannot verify
    that and does not try -- it is the caller's invariant, enforced in
    `features/session.py` where the baseline is captured.

    **Sample vs population standard deviation is unstated (F-010).** Sample
    (n-1) is used, being the convention for a volatility estimate from a
    sample of returns; at n=30 the difference is ~1.7% of the value, which is
    material against D12's 1-point VRP bands. Flagged, not silently chosen.
    """
    if len(daily_closes) < 15:
        return 0.0

    window = daily_closes[-31:]
    returns = [math.log(b / a) for a, b in pairwise(window) if a > 0 and b > 0]
    if len(returns) < 2:
        return 0.0
    return statistics.stdev(returns) * math.sqrt(252.0) * 100.0


def body_and_range(bar: Candle) -> tuple[float, float]:
    """Absolute body and full range of a bar, in price units.

    Not `body_ratio` -- these two quantities are unambiguous, and section 26.1's
    CANDLE methods need them directly (`base = avg body * 2`, `base = avg
    range`). Provided so the target module is not blocked on F-012 for the
    parts that are actually specified.
    """
    return abs(bar.close - bar.open), bar.high - bar.low


def require_bars(bars: tuple[Candle, ...], minimum: int, *, what: str) -> tuple[Candle, ...]:
    """Refuse loudly when a feature has too little history to be computed."""
    usable = closed(bars)
    if len(usable) < minimum:
        raise DataError(
            f"{what} needs {minimum} closed bars, have {len(usable)}",
            reason="insufficient_bars",
        )
    return usable
