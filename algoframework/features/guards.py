"""The named-guard registry.

GUARDRAILS.md I4 forbids ``UNAVAILABLE -> 0.0`` and bans four syntactic forms
outright::

    value or 0.0        value if value else 0
    dict.get(k, 0.0)    float(value or 0)

...but allows "an explicit, named, tested guard -- documented in the manual and
covered by a test asserting that exact case", registered here "with a docstring
citing its source in the manual".

**This module is the sole exemption.** ``tools/lint`` permits the forbidden
forms in this file and nowhere else in the tree. That is the whole enforcement
mechanism, and it is deliberately crude: there is no decorator to apply, no
allowlist to edit, no per-line ``noqa`` to sprinkle. If you want a coercion, it
lives here, it gets a name, and it cites the manual. See docs/FINDINGS.md F-063
for why the mechanism had to be designed before the Phase 0 lint rule could be
written.

Every guard is registered so that:
  * a test can enumerate them and assert each has a manual citation;
  * a card can name the guards that fired in ``Decision.degraded_inputs``;
  * an operator reading a log can grep the guard name back to a manual section.

**What a guard is not.** A guard is a documented, bounded substitution with a
citation. It is not permission to fill a gap with something reasonable-looking.
Where the manual does not specify a fallback, the value stays ``None`` and
propagates to a refusal (GUARDRAILS.md section 0).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Guard:
    """One named coercion, with the manual section that authorises it."""

    name: str
    source: str
    description: str

    def __str__(self) -> str:
        return self.name


_REGISTRY: dict[str, Guard] = {}


def register(name: str, *, source: str, description: str) -> Guard:
    """Register a named guard. Duplicate names are a programming error."""
    if name in _REGISTRY:
        raise ValueError(f"guard {name!r} is already registered")
    if not source.strip():
        raise ValueError(f"guard {name!r} must cite a source in the manual")
    guard = Guard(name=name, source=source, description=description)
    _REGISTRY[name] = guard
    return guard


def registry() -> Mapping[str, Guard]:
    """All registered guards, read-only."""
    return MappingProxyType(_REGISTRY)


# ---------------------------------------------------------------------------
# Sentinels
#
# the strategy spec and ARCHITECTURE.md section 3.1: these are
# deliberate out-of-band values that fail every downstream threshold rather
# than passing quietly. Do not "clean them up".
#
# Note the open question in docs/FINDINGS.md F-022: D2's DOM cap treats
# ask_bid_ratio > 3.0 as a CAP (score 2), not a skip, so a wholly absent bid
# book still yields a scoring value. That is the manual's behaviour; it is
# flagged, not changed.
# ---------------------------------------------------------------------------

#: the strategy spec: invalid book -> 999.0
SPREAD_PCT_INVALID: float = 999.0

#: the strategy spec: bid_qty <= 0 -> 999.0
ASK_BID_RATIO_INVALID: float = 999.0


# ---------------------------------------------------------------------------
# Guards -- the strategy spec, OptionQuote derived properties
# ---------------------------------------------------------------------------

G_LTP_CHANGE_NO_PREV_CLOSE = register(
    "ltp_change_pct.prev_close_nonpositive",
    source="the strategy spec",
    description="prev_close <= 0 -> ltp_change_pct = 0.0",
)

G_MID_INVALID_BOOK = register(
    "mid.invalid_book",
    source="the strategy spec",
    description="bid or ask <= 0 (or absent) -> mid falls back to ltp",
)

G_SPREAD_PCT_INVALID_BOOK = register(
    "spread_pct.invalid_book",
    source="the strategy spec",
    description="invalid book -> spread_pct = 999.0 sentinel",
)

G_ASK_BID_RATIO_NO_BID = register(
    "ask_bid_ratio.bid_qty_nonpositive",
    source="the strategy spec",
    description="bid_qty <= 0 (or absent) -> ask_bid_ratio = 999.0 sentinel",
)


def ltp_change_pct(ltp: float, prev_close: float | None) -> float:
    """``(ltp - prev_close) / prev_close * 100``.

    Guard: ``prev_close <= 0 -> 0.0`` (the strategy spec).
    ``prev_close is None`` takes the same branch: the manual writes the
    condition as ``<= 0`` because its source could not express absence, and a
    missing previous close is strictly less informative than a zero one.

    Worked (section 3.1): ``(110.5 - 100) / 100 = +10.50%``.
    """
    if prev_close is None or prev_close <= 0:
        return 0.0
    return (ltp - prev_close) / prev_close * 100.0


def mid(bid: float | None, ask: float | None, ltp: float) -> float:
    """``(bid + ask) / 2``, falling back to ``ltp`` on an invalid book.

    Guard: ``either <= 0 -> ltp`` (the strategy spec).

    Worked (section 3.1): ``(110.0 + 111.0) / 2 = 110.5``.
    """
    if bid is None or ask is None or bid <= 0 or ask <= 0:
        return ltp
    return (bid + ask) / 2.0


def spread_pct(bid: float | None, ask: float | None, ltp: float) -> float:
    """``(ask - bid) / mid * 100``, or the 999.0 sentinel.

    Guard: ``invalid book -> 999.0`` (the strategy spec).

    The manual never defines "invalid book" -- see docs/FINDINGS.md F-025. The
    condition implemented here is the widest reading that cannot produce a
    plausible-but-wrong number: a quote is invalid if either side is absent or
    non-positive, if the book is crossed (``ask < bid``), or if ``mid`` is
    non-positive (which would otherwise divide by zero). Every one of those
    yields the sentinel, which fails every downstream threshold.

    Worked (section 3.1): ``1.0 / 110.5 = 0.90%``.
    """
    if bid is None or ask is None or bid <= 0 or ask <= 0 or ask < bid:
        return SPREAD_PCT_INVALID
    m = mid(bid, ask, ltp)
    if m <= 0:
        return SPREAD_PCT_INVALID
    return (ask - bid) / m * 100.0


def ask_bid_ratio(ask_qty: int | None, bid_qty: int | None) -> float:
    """``ask_qty / bid_qty``, or the 999.0 sentinel.

    Guard: ``bid_qty <= 0 -> 999.0`` (the strategy spec). An absent
    ``ask_qty`` takes the same branch: the ratio is unknowable either way, and
    the sentinel is the only answer that does not invent depth.

    Worked (section 3.1): ``1800 / 1500 = 1.20``.
    """
    if bid_qty is None or bid_qty <= 0 or ask_qty is None:
        return ASK_BID_RATIO_INVALID
    return ask_qty / bid_qty


# ---------------------------------------------------------------------------
# Guards -- the strategy spec, OI change
#
# The five rows are NOT disjoint and the manual states no evaluation order
# (docs/FINDINGS.md F-024). The order below is the only one that reproduces all
# five stated outputs: zero-base is tested FIRST, because the thin-base branch
# divides by oi_prev and would raise on a zero base.
# ---------------------------------------------------------------------------

#: the strategy spec constants.
OI_THIN_BASE = 100_000
OI_SMALL_DELTA = 10_000
OI_ZERO_BASE_MIN = 10_000
OI_CAP_PCT = 100.0

G_OI_ZERO_BASE_TINY = register(
    "oi_change_pct.zero_base_tiny",
    source="the strategy spec",
    description="oi_prev == 0 and oi < 10,000 -> 0.0 (a strike going 0 -> 5 is not buildup)",
)

G_OI_ZERO_BASE_REAL = register(
    "oi_change_pct.zero_base_real",
    source="the strategy spec",
    description="oi_prev == 0 and oi >= 10,000 -> +100.0",
)

G_OI_THIN_BASE_SMALL_DELTA = register(
    "oi_change_pct.thin_base_small_delta",
    source="the strategy spec",
    description="oi_prev < 100,000 and |delta OI| < 10,000 -> 0.0",
)

G_OI_UNAVAILABLE = register(
    "oi_change_pct.unavailable",
    source="GUARDRAILS.md I4 (the manual does not cover absent OI)",
    description="oi or oi_prev is None -> None, propagating a refusal rather than 0.0",
)


def oi_change_pct(oi: int | None, oi_prev: int | None) -> float | None:
    """``(oi - oi_prev)/oi_prev * 100`` with the strategy spec's guards.

    Returns **None** when either value is absent. The manual's guards are all
    written against numbers -- it never contemplates a missing OI -- so absence
    falls to I4: it is not zero, and it propagates to a refusal.

    Evaluation order (F-024, inferred, not stated):
      1. absent        -> None
      2. zero base     -> 0.0 or +100.0 by the oi >= 10,000 test
      3. thin base + small delta -> 0.0
      4. otherwise raw %, capped at +/-100

    Zero base must be tested before thin base: a zero base *is* a thin base, and
    the thin-base branch divides by it.

    NOTE on the cap (F-024, open): the manual states +/-100% under "thin base,
    real delta". Whether it also caps a healthy base is unstated. Applied
    globally here because an uncapped reading is unbounded and D2 reads only the
    SIGN -- but this is an inference and is flagged.
    """
    if oi is None or oi_prev is None:
        return None

    if oi_prev == 0:
        return OI_CAP_PCT if oi >= OI_ZERO_BASE_MIN else 0.0

    delta = oi - oi_prev
    if oi_prev < OI_THIN_BASE and abs(delta) < OI_SMALL_DELTA:
        return 0.0

    raw = delta / oi_prev * 100.0
    return max(-OI_CAP_PCT, min(OI_CAP_PCT, raw))


# ---------------------------------------------------------------------------
# Guards -- the strategy spec, chain features
# ---------------------------------------------------------------------------

#: the strategy spec: CE <= 0 -> 1.0 if PE <= 0 else 9.99.
PCR_BOTH_EMPTY = 1.0
PCR_NO_CALLS = 9.99

G_PCR_BOTH_EMPTY = register(
    "pcr.both_sides_empty",
    source="the strategy spec",
    description="CE OI <= 0 and PE OI <= 0 -> pcr = 1.0 (neutral)",
)

G_PCR_NO_CALLS = register(
    "pcr.no_call_oi",
    source="the strategy spec",
    description="CE OI <= 0 with PE OI > 0 -> pcr = 9.99 sentinel",
)

G_SPOT_MOVE_NO_PREV_CLOSE = register(
    "spot_move_pct.y_close_nonpositive",
    source="the strategy spec",
    description="y_close <= 0 -> spot_move_pct = 0.0",
)

G_OI_CONCENTRATION_THIN = register(
    "oi_concentration.thin_neighbours",
    source="the strategy spec",
    description="fewer than 2 live neighbours -> oi_concentration = 1.0",
)


def pcr(ce_oi_total: float | None, pe_oi_total: float | None) -> float:
    """``sum(PE OI) / sum(CE OI)`` with the section 3.3 sentinels.

    Note the 9.99 sentinel is NOT out-of-band the way spread_pct's 999.0 is:
    D4 scores ``PE: pcr > 1.0 -> 1`` and post-noon D7 scores
    ``CE: pcr >= 1.30 -> 3``, so a chain with zero CE open interest awards the
    CE side the maximum post-noon D7. Flagged as F-023; implemented as written.
    """
    if ce_oi_total is None or pe_oi_total is None:
        return PCR_BOTH_EMPTY
    if ce_oi_total <= 0:
        return PCR_BOTH_EMPTY if pe_oi_total <= 0 else PCR_NO_CALLS
    return pe_oi_total / ce_oi_total


def spot_move_pct(spot: float, y_close: float | None) -> float:
    """``(spot - y_close)/y_close * 100``; ``y_close <= 0 -> 0.0``."""
    if y_close is None or y_close <= 0:
        return 0.0
    return (spot - y_close) / y_close * 100.0
