"""Chain-wide features: PCR, max pain, OI concentration.

PLAN.md Phase 2 task 4. Formulas verbatim from the strategy spec;
the named guards live in `features/guards.py` with their citations.
"""

from __future__ import annotations

from collections.abc import Mapping

from algoframework.core.contracts import OptionQuote
from algoframework.features import guards

#: the strategy spec: empty chain -> 0.0.
MAX_PAIN_EMPTY = 0.0

ChainQuotes = Mapping[tuple[float, str], OptionQuote]


def total_oi(chain: ChainQuotes, option_type: str) -> int | None:
    """Sum OI across one side. ``None`` if no leg on that side reports OI.

    None rather than 0 because "no strike told us its OI" and "every strike has
    zero OI" are different facts, and PCR's guard branches on the difference.
    """
    values = [q.oi for q in chain.values() if q.option_type == option_type and q.oi is not None]
    if not values:
        return None
    return sum(values)


def pcr(chain: ChainQuotes) -> float:
    """``sum(PE OI) / sum(CE OI)``, with section 3.3's sentinels."""
    return guards.pcr(total_oi(chain, "CE"), total_oi(chain, "PE"))


def max_pain(chain: ChainQuotes) -> float:
    """``argmin_K [ sum_CE oi*(K-s)+ + sum_PE oi*(s-K)+ ]``.

    The strike at which option writers lose least -- i.e. where the most
    contracts expire worthless. the strategy spec; feeds D7 pre-noon.

    Empty chain -> 0.0 (the manual's guard). Note that 0.0 is also a
    syntactically valid strike, so D7's thin-chain guard (F-035) is what stops
    a meaningless argmin being scored +/-3 -- this function cannot tell the
    difference and does not pretend to.

    Ties resolve to the LOWEST strike. The manual does not say; recorded in
    F-026's neighbourhood as an inference, and it only matters on a chain flat
    enough that D7's guard should already have fired.
    """
    strikes = sorted({k for k, _ in chain})
    if not strikes:
        return MAX_PAIN_EMPTY

    best_strike, best_pain = MAX_PAIN_EMPTY, None
    for candidate in strikes:
        pain = 0.0
        for (strike, option_type), quote in chain.items():
            if quote.oi is None:
                continue
            if option_type == "CE" and candidate > strike:
                pain += quote.oi * (candidate - strike)
            elif option_type == "PE" and candidate < strike:
                pain += quote.oi * (strike - candidate)
        if best_pain is None or pain < best_pain:
            best_strike, best_pain = candidate, pain
    return best_strike


def oi_concentration(
    chain: ChainQuotes, strike: float, *, step: float, option_type: str | None = None
) -> float:
    """``strike OI / mean OI at +/-1, +/-2 steps``.

    **The manual leaves three things unstated (F-026):** whether the strike's own
    OI is in the denominator, which side's OI is counted, and what makes a
    neighbour "live". Implemented as: the strike's own OI is EXCLUDED from the
    mean (it is the numerator; including it would damp exactly the spike the
    ratio exists to detect); ``option_type=None`` sums both sides; a neighbour is
    live when it reports OI at all.

    Guard: fewer than 2 live neighbours -> 1.0 (section 3.3), i.e. "no signal",
    not "no concentration".
    """

    def oi_at(k: float) -> int | None:
        if option_type is not None:
            quote = chain.get((k, option_type))
            return quote.oi if quote else None
        legs = [chain.get((k, t)) for t in ("CE", "PE")]
        values = [leg.oi for leg in legs if leg is not None and leg.oi is not None]
        return sum(values) if values else None

    own = oi_at(strike)
    if own is None or own <= 0:
        return 1.0

    neighbours = [
        value
        for offset in (-2, -1, 1, 2)
        if (value := oi_at(strike + offset * step)) is not None and value > 0
    ]
    if len(neighbours) < 2:
        return 1.0
    return own / (sum(neighbours) / len(neighbours))


def atm_strike(chain: ChainQuotes, spot: float) -> float | None:
    """Nearest strike to spot.

    **F-015: the manual never defines ATM.** Nearest by absolute distance;
    an exact tie takes the LOWER strike so the choice is deterministic rather
    than dependent on dict ordering. Flagged, not invented silently -- this
    feeds D2's distance scaling, D10's gamma leg and the straddle.
    """
    strikes = sorted({k for k, _ in chain})
    if not strikes:
        return None
    return min(strikes, key=lambda k: (abs(k - spot), k))


def straddle(chain: ChainQuotes, strike: float) -> float | None:
    """ATM CE + PE. Feeds the STRADDLE target method (section 26.1).

    **F-029: the manual does not say whether this is ltp or mid.** Uses ltp,
    because `OptionQuote.ltp` is the only price guaranteed present (mid falls
    back to ltp anyway via its named guard). Returns None if either leg is
    missing rather than halving the straddle.
    """
    ce, pe = chain.get((strike, "CE")), chain.get((strike, "PE"))
    if ce is None or pe is None:
        return None
    return ce.ltp + pe.ltp
