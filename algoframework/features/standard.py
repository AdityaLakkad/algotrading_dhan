"""The standard feature set, wired to a snapshot.

PLAN.md Phase 2 task 1 asked for "declarative specs"; this is the declaration.
Each spec names its manual source and what degrades without it, so a card's
`degraded_inputs` is self-explaining six months later.

Strategy-agnostic on purpose. A strategy's signals consume these; so does
the example strategy; so will anything else. Nothing here knows what a
dimension is.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from algoframework.core.contracts import Snapshot
from algoframework.features import chain as chain_features
from algoframework.features import guards
from algoframework.features.base import FeatureEngine, FeatureSpec


def _chain(inputs: Mapping[str, Any]) -> Any:
    return inputs["snapshot"].chain


def _straddle(inputs: Mapping[str, Any]) -> float | None:
    """ATM CE + PE, or None when there is no ATM to speak of.

    Explicitly None rather than `atm_strike(...) or 0.0`: an empty chain has no
    ATM, and strike 0.0 is not a fallback -- it is a fabricated strike that
    would silently produce a fabricated straddle (GUARDRAILS.md I4).
    """
    atm = chain_features.atm_strike(_chain(inputs), inputs["snapshot"].spot)
    if atm is None:
        return None
    return chain_features.straddle(_chain(inputs), atm)


def _oi_concentration_atm(inputs: Mapping[str, Any]) -> float | None:
    """Concentration at the ATM strike, or None when there is no ATM."""
    atm = chain_features.atm_strike(_chain(inputs), inputs["snapshot"].spot)
    if atm is None:
        return None
    return chain_features.oi_concentration(
        _chain(inputs), atm, step=inputs.get("strike_step", 50.0)
    )


def _supertrend(inputs: Mapping[str, Any]) -> Any:
    """Supertrend on the 5m CLOSED bars of the underlying.

    None when there is too little history -- an indicator computed on fewer bars
    than its period is a different indicator, not a rough one.
    """
    from algoframework.features.indicators import latest_supertrend

    bars = inputs["snapshot"].candles.get("5m", ())
    if not bars:
        return None
    return latest_supertrend(
        bars,
        period=int(inputs.get("supertrend_period", 10)),
        multiplier=float(inputs.get("supertrend_multiplier", 3.0)),
    )


def _iv_atm(inputs: Mapping[str, Any]) -> float | None:
    """ATM implied volatility, in PERCENTAGE POINTS (11.3, not 0.113).

    Requires `pricing`, which has no defaults: the Black-Scholes inputs are
    specified in no document (docs/FINDINGS.md F-013). Returns None when it is
    absent, so the feature is reported unavailable and named on the card rather
    than silently computed from an assumed rate.

    Broker IV is NOT used as a fallback -- GUARDRAILS.md section 2 rule 11 keeps
    `iv_broker` away from strategies entirely.
    """
    from algoframework.features.pricing import implied_volatility, year_fraction

    pricing = inputs.get("pricing")
    if pricing is None:
        return None

    snap = inputs["snapshot"]
    atm = chain_features.atm_strike(_chain(inputs), snap.spot)
    if atm is None:
        return None
    quote = snap.chain.get((atm, "CE"))
    if quote is None:
        return None

    t = year_fraction(snap.ts, quote.expiry, pricing)
    price = quote.mid if pricing.iv_price_basis == "mid" else quote.ltp
    iv = implied_volatility(price, snap.spot, atm, t, pricing, is_call=True)
    if iv is None:
        return None
    return iv * 100.0


def build_engine() -> FeatureEngine:
    """Every feature the framework can compute from a snapshot alone.

    Features needing session state (`spot_move_pct` needs yesterday's close) or
    history (`hv30`, `vol_velocity`) take it from `inputs`, which the runner
    supplies alongside the snapshot. A missing input makes the feature
    unavailable and NAMED, never zero.
    """
    return FeatureEngine(
        (
            FeatureSpec(
                name="atm_strike",
                compute=lambda i: chain_features.atm_strike(_chain(i), i["snapshot"].spot),
                requires=frozenset({"snapshot"}),
                degrades="no ATM reference; strike selection impossible",
                source="the strategy spec (ATM-only engine); F-015 -- never defined",
            ),
            FeatureSpec(
                name="spot_move_pct",
                compute=lambda i: guards.spot_move_pct(i["snapshot"].spot, i.get("y_close")),
                requires=frozenset({"snapshot", "y_close"}),
                degrades="D11 and the trending/range_bound flags unavailable",
                source="the strategy spec",
            ),
            FeatureSpec(
                name="pcr",
                compute=lambda i: chain_features.pcr(_chain(i)),
                requires=frozenset({"snapshot"}),
                degrades="D4 and post-noon D7 unavailable",
                source="the strategy spec",
            ),
            FeatureSpec(
                name="max_pain",
                compute=lambda i: chain_features.max_pain(_chain(i)),
                requires=frozenset({"snapshot"}),
                degrades="pre-noon D7 unavailable",
                source="the strategy spec",
            ),
            FeatureSpec(
                name="straddle",
                compute=_straddle,
                requires=frozenset({"snapshot"}),
                degrades="the STRADDLE target method is unavailable; targets fall to FLOOR",
                source="the strategy spec",
            ),
            FeatureSpec(
                name="oi_concentration_atm",
                compute=_oi_concentration_atm,
                requires=frozenset({"snapshot"}),
                degrades="D7's thin-chain guard cannot fire",
                source="the strategy spec; F-026 -- formula ambiguous",
            ),
            FeatureSpec(
                name="supertrend",
                compute=_supertrend,
                requires=frozenset({"snapshot"}),
                degrades="no trend signal; trend-following strategies cannot enter",
                source="standard indicator (ATR + band carry-forward), not a strategy rule",
            ),
            FeatureSpec(
                name="iv",
                compute=_iv_atm,
                requires=frozenset({"snapshot", "pricing"}),
                degrades="IV unavailable; anything scaling by volatility is refused",
                source="ARCHITECTURE.md section 2 (BSM in-framework); inputs are F-013",
            ),
            FeatureSpec(
                name="sma_fast",
                compute=lambda i: i.get("sma_fast"),
                degrades="fast spot SMA still warming; no crossover signal yet",
                source="trailing time-windowed mean of spot (features/rolling.py), not a strategy rule",
            ),
            FeatureSpec(
                name="sma_slow",
                compute=lambda i: i.get("sma_slow"),
                degrades="slow spot SMA still warming; no crossover signal yet",
                source="trailing time-windowed mean of spot (features/rolling.py), not a strategy rule",
            ),
            FeatureSpec(
                name="sma_signal",
                compute=lambda i: i.get("sma_signal"),
                degrades="fast/slow SMA relationship unknown until both windows are covered",
                source="crossover of sma_fast and sma_slow (features/rolling.py)",
            ),
        )
    )


def inputs_for(
    snap: Snapshot,
    *,
    y_close: float | None = None,
    strike_step: float = 50.0,
    pricing: Any = None,
    supertrend_period: int = 10,
    supertrend_multiplier: float = 3.0,
    sma_fast: float | None = None,
    sma_slow: float | None = None,
    sma_signal: str | None = None,
) -> dict[str, Any]:
    """Assemble the input mapping the engine consumes.

    `pricing` is the operator's `PricingConfig`, or None. None is not a
    degraded mode to be papered over -- it makes `iv` unavailable and named,
    which is the correct outcome until F-013 is ruled.
    """
    return {
        "snapshot": snap,
        "y_close": y_close,
        "strike_step": strike_step,
        "pricing": pricing,
        "supertrend_period": supertrend_period,
        "supertrend_multiplier": supertrend_multiplier,
        "sma_fast": sma_fast,
        "sma_slow": sma_slow,
        "sma_signal": sma_signal,
    }
