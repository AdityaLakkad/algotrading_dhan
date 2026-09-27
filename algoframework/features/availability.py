"""Bridging raw source fields to derived features.

**The gap this closes.** A `DataSource` declares what the BROKER sends -- `ltp`,
`oi`, `bid`, `ask`. A `Strategy` declares what it THINKS IN -- `spot_move_pct`,
`atm_strike`, `pcr`. Comparing the two sets directly means no derived feature is
ever available and every strategy is refused at startup, however healthy the
feed. Found by running the paper session end to end; no unit test would have
caught it, because both halves were individually correct.

ARCHITECTURE.md section 3.1 already names the answer:
`Availability.DERIVED = "framework computes it"`. This module is what decides
which features earn that label: a feature is DERIVED when the source can supply
every input it needs, and UNAVAILABLE otherwise -- so a strategy asking for
`pcr` from a source with no `oi` is still refused, which is the point.
"""

from __future__ import annotations

from collections.abc import Mapping

from algoframework.core.contracts import Availability, SourceCapabilities
from algoframework.features.base import FeatureSpec

#: Feature name -> the raw source fields it needs.
#: Declared here rather than on each spec because it is a property of the
#: SOURCE contract, not of the computation, and it is what preflight checks.
DERIVATION_INPUTS: Mapping[str, frozenset[str]] = {
    "spot_move_pct": frozenset({"spot"}),
    "atm_strike": frozenset({"spot"}),
    "straddle": frozenset({"ltp", "spot"}),
    "pcr": frozenset({"oi"}),
    "max_pain": frozenset({"oi"}),
    "oi_concentration": frozenset({"oi"}),
    "oi_change_pct": frozenset({"oi", "oi_prev"}),
    "ltp_change_pct": frozenset({"ltp", "prev_close"}),
    "spread_pct": frozenset({"bid", "ask"}),
    "ask_bid_ratio": frozenset({"bid_qty", "ask_qty"}),
    "iv": frozenset({"ltp", "spot"}),
    "atm_greeks": frozenset({"ltp", "spot"}),
    "atm_broker_greeks": frozenset({"iv_broker", "broker_greeks"}),
    "delta": frozenset({"ltp", "spot"}),
    "gamma": frozenset({"ltp", "spot"}),
    "theta": frozenset({"ltp", "spot"}),
    "vega": frozenset({"ltp", "spot"}),
    "supertrend": frozenset({"candle_ohlc"}),
    "vol_velocity": frozenset({"candle_volume"}),
    "hv30": frozenset({"daily_closes"}),
    "body_ratio": frozenset({"candle_ohlc"}),
    # Trailing time-windowed means of the spot; the runner accumulates them
    # from `spot` on each snapshot (features/rolling.py).
    "sma_fast": frozenset({"spot"}),
    "sma_slow": frozenset({"spot"}),
    "sma_signal": frozenset({"spot"}),
}


def can_derive(feature: str, source: SourceCapabilities) -> bool:
    """Can this source supply everything `feature` needs?

    An unknown feature is NOT derivable. Silence is not evidence that the
    framework can compute something (same principle as
    `SourceCapabilities.availability`).
    """
    inputs = DERIVATION_INPUTS.get(feature)
    if inputs is None:
        return False
    return all(source.availability(field) is not Availability.UNAVAILABLE for field in inputs)


def with_derived(
    source: SourceCapabilities, *, extra: Mapping[str, frozenset[str]] | None = None
) -> SourceCapabilities:
    """Return capabilities augmented with everything the framework can derive.

    Raw fields keep their declared availability; derived features are added as
    `DERIVED` only when their inputs are present. A source that cannot supply
    `oi` still reports `pcr` as UNAVAILABLE, so the refusal is preserved
    exactly where it should be.
    """
    table = dict(DERIVATION_INPUTS)
    if extra:
        table.update(extra)

    fields = dict(source.fields)
    for feature, inputs in table.items():
        if feature in fields and fields[feature] is not Availability.UNAVAILABLE:
            continue  # the source supplies it directly; do not downgrade
        derivable = all(
            source.availability(field) is not Availability.UNAVAILABLE for field in inputs
        )
        fields[feature] = Availability.DERIVED if derivable else Availability.UNAVAILABLE

    return SourceCapabilities(name=source.name, granularity=source.granularity, fields=fields)


def specs_derivable(specs: tuple[FeatureSpec, ...], source: SourceCapabilities) -> tuple[str, ...]:
    """Which of these specs the source can actually feed. For diagnostics."""
    return tuple(
        spec.name
        for spec in specs
        if all(
            source.availability(field) is not Availability.UNAVAILABLE for field in spec.requires
        )
    )
