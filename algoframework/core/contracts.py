"""Canonical contracts. Every dataclass in ARCHITECTURE.md section 3.

All frozen. "Immutability removes an entire class of 'who mutated this' bugs",
and it is what lets a snapshot be persisted as the replay substrate with
confidence that nothing edited it between assembly and logging.

Two structural rules are carried here rather than being left to convention:

  * ``Snapshot.market_mode`` is REQUIRED. No order exists without a snapshot and
    no snapshot exists without a market mode -- ARCHITECTURE.md section 8,
    closing defect A3.
  * ``OrderRequest.strategy_tag`` has NO DEFAULT. An untagged order cannot be
    constructed. GUARDRAILS.md I10; this is the SEBI algo-ID mechanism, and it
    is enforcement by construction because validation can be skipped.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Any, Literal

from algoframework.features import guards

# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class Availability(Enum):
    """What a source can tell you about a field. ARCHITECTURE.md section 3.1."""

    AVAILABLE = "available"
    #: The source cannot provide it. NEVER coerce to 0.0 (GUARDRAILS.md I4).
    UNAVAILABLE = "unavailable"
    #: The framework computes it -- e.g. IV via BSM rather than iv_broker.
    DERIVED = "derived"


class MarketMode(Enum):
    """the strategy spec, market gate outcomes."""

    NORMAL = "normal"
    #: Outside 09:15-15:35 IST. Scored and logged, forced non-live-eligible.
    OFF_HOURS = "off_hours"
    #: Snapshot age > 300s. Refused.
    STALE = "stale"
    #: Weekend or a session.holidays entry.
    CLOSED = "closed"


class Verdict(Enum):
    """the strategy spec. SIT_OUT is the regime-C / budget-day framing."""

    ENTER = "enter"
    WATCH = "watch"
    SKIP = "skip"
    SIT_OUT = "sit_out"


class Side(Enum):
    CE = "CE"
    PE = "PE"


class OrderState(Enum):
    """the strategy spec; PLAN.md Phase 4."""

    SUBMITTED = "submitted"
    OPEN = "open"
    FILLED = "filled"
    PARTIAL = "partial"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    FAILED = "failed"


# ---------------------------------------------------------------------------
# Instruments and quotes
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Instrument:
    """A tradable contract, resolved from the scrip master.

    ``lot_size`` is carried on the instrument rather than looked up at use
    time, so that a decision, an order and a fill all agree about the lot size
    in force when they were made. GUARDRAILS.md section 2 rule 3: NIFTY's lot
    size changed in Jan 2026 and will change again.
    """

    security_id: str
    symbol: str
    underlying: str
    exchange_segment: str
    instrument_type: str
    lot_size: int
    tick_size: float
    expiry: date | None = None
    strike: float | None = None
    option_type: Literal["CE", "PE"] | None = None

    def __post_init__(self) -> None:
        if self.lot_size <= 0:
            raise ValueError(f"lot_size must be positive, got {self.lot_size}")
        if self.tick_size <= 0:
            raise ValueError(f"tick_size must be positive, got {self.tick_size}")


@dataclass(frozen=True, slots=True)
class OptionQuote:
    """One option leg at one instant. ARCHITECTURE.md section 3.1.

    Optional fields are genuinely optional: ``None`` means the source could not
    provide the value. It is never a stand-in for zero.
    """

    security_id: str
    underlying: str
    strike: float
    option_type: Literal["CE", "PE"]
    expiry: date
    ltp: float
    prev_close: float | None
    bid: float | None
    ask: float | None
    bid_qty: int | None
    ask_qty: int | None
    oi: int | None
    oi_prev: int | None
    volume: int | None
    #: Logged as a cross-check only. GUARDRAILS.md section 2 rule 11: this
    #: NEVER reaches a strategy. IV is computed via BSM in features/pricing.py.
    iv_broker: float | None
    #: Exchange timestamp, when the source provides one. The Dhan option-chain
    #: REST payload carries NO timestamp of any kind (docs/FINDINGS.md F-084),
    #: so this is None for chain-sourced quotes; the WS feed supplies it for
    #: tick-sourced ones. Stamping it with receive time would fabricate an
    #: exchange time and make staleness self-referential -- the age of a stale
    #: quote would always compute as zero.
    ts_exchange: datetime | None
    ts_receive: datetime

    # -- derived properties, the strategy spec --------------------
    #
    # Each delegates to a registered guard in features/guards.py. They are
    # properties rather than stored fields so that a persisted quote and a
    # recomputed one can never disagree.

    @property
    def ltp_change_pct(self) -> float:
        """``(ltp - prev_close)/prev_close * 100``; ``prev_close <= 0 -> 0.0``."""
        return guards.ltp_change_pct(self.ltp, self.prev_close)

    @property
    def mid(self) -> float:
        """``(bid+ask)/2``; either ``<= 0 -> ltp``."""
        return guards.mid(self.bid, self.ask, self.ltp)

    @property
    def spread_pct(self) -> float:
        """``(ask-bid)/mid * 100``; invalid book -> 999.0."""
        return guards.spread_pct(self.bid, self.ask, self.ltp)

    @property
    def ask_bid_ratio(self) -> float:
        """``ask_qty/bid_qty``; ``bid_qty <= 0 -> 999.0``."""
        return guards.ask_bid_ratio(self.ask_qty, self.bid_qty)


@dataclass(frozen=True, slots=True)
class BrokerGreeks:
    """Greeks as published by the broker. Cross-check only.

    Deliberately NOT a field on ``OptionQuote``. GUARDRAILS.md section 2 rule 11
    keeps ``iv_broker`` away from strategies; the same reasoning applies to
    broker greeks, and the cheapest way to guarantee it is to keep them off the
    object a strategy receives. ``normalize.py`` returns them in a parallel
    mapping that only the observability layer and Phase 2's IV cross-check read.

    PLAN.md Phase 2: "Computed delta agrees with Dhan's published chain delta
    within 0.02 across a live chain (sanity, not authority)."
    """

    delta: float | None
    gamma: float | None
    theta: float | None
    vega: float | None


@dataclass(frozen=True, slots=True)
class Candle:
    """One CLOSED bar.

    There is no ``is_closed`` flag, because an unclosed bar is never
    represented. GUARDRAILS.md I3: the forming bar does not exist.
    ``BarBuilder`` (Phase 1) emits these only on close.
    """

    ts_open: datetime
    ts_close: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int | None


# ---------------------------------------------------------------------------
# Capability
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SourceCapabilities:
    """What a data source honestly reports it can provide.

    ARCHITECTURE.md section 4. "Honestly declared" is the operative word: a
    source claiming a field it cannot deliver defeats the whole contract, so
    Phase 1 task 7 declares these against real payloads, not documentation.
    """

    name: str
    granularity: Any  # timedelta; Any avoids an import cycle in the stub phase
    fields: Mapping[str, Availability]

    def availability(self, field_name: str) -> Availability:
        """Availability of one field. Unknown fields are UNAVAILABLE.

        Unknown means the source never declared it, which is not evidence that
        it exists. GUARDRAILS.md section 3: unknown data field -> None, never
        0.0; the structural analogue is UNAVAILABLE, never AVAILABLE.
        """
        return self.fields.get(field_name, Availability.UNAVAILABLE)


@dataclass(frozen=True, slots=True)
class FeatureRequirements:
    """What a strategy needs. ARCHITECTURE.md section 4."""

    #: Absent -> REFUSE.
    required: frozenset[str]
    #: feature name -> what degrades without it. Absent -> RUN_DEGRADED.
    optional: Mapping[str, str] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Everything the strategy sees, at one instant. ARCHITECTURE.md 3.2.

    ``candles`` holds CLOSED bars only, keyed by timeframe ("1s", "1m", "5m").
    ``chain`` is keyed by ``(strike, option_type)``.

    ``market_mode`` is required and has no default. Defect A3 was a runner that
    ignored it; making it mandatory means the value cannot be absent at the
    point an order is contemplated.
    """

    underlying: str
    spot: float
    vix: float | None
    chain: Mapping[tuple[float, str], OptionQuote]
    candles: Mapping[str, tuple[Candle, ...]]
    market_mode: MarketMode
    #: IST, from the injected Clock. Never datetime.now().
    ts: datetime
    source_caps: SourceCapabilities

    def quote(self, strike: float, option_type: str) -> OptionQuote | None:
        """One leg, or None if the chain does not carry it."""
        return self.chain.get((strike, option_type))


# ---------------------------------------------------------------------------
# Decision
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ExitPlan:
    """Targets and stops attached to a decision. the strategy spec."""

    t1: float
    t2: float
    t3: float
    #: Backup premium SL: entry * 0.78 (DTE >= 3) or * 0.85 (DTE <= 2).
    backup_sl: float
    #: entry - backup_sl.
    r: float
    #: y-extreme when D11 == 2, else spot -/+ 0.4%. See FINDINGS.md F-018:
    #: the manual computes this but never states what breaching it does.
    spot_sl: float | None
    method: str
    #: Optional time-boxed exit, in seconds from entry. For strategies whose
    #: edge decays on a clock rather than a price level. None means "no time
    #: limit"; the price levels above are then the only exits.
    #:
    #: NOTE: the framework's StopEvaluator runs on 5m CLOSES (I5), so a hold
    #: shorter than one bar cannot be stopped out by it. A strategy setting a
    #: sub-5-minute hold is relying on this timer, not on the stop.
    max_hold_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class Decision:
    """One card. ARCHITECTURE.md section 3.4.

    ``reasoning`` is OPAQUE to the framework. A strategy puts its scores,
    cluster discounts, tier, risk flags, traps fired, the shadow weighted score
    and ``regime_shadow_intraday`` in there. The framework persists it verbatim
    and never interprets it.

    ``live_eligible`` lets a strategy say "ENTER, but
    not with real money" and the framework honours it. It defaults to False --
    GUARDRAILS.md section 3: promoted only when every gate passes.
    """

    verdict: Verdict
    side: Side | None
    instrument: Instrument | None
    size_lots: int
    exit_plan: ExitPlan | None
    #: Named, never silent. Every guard that fired and every optional feature
    #: that was missing appears here and on every persisted row.
    degraded_inputs: tuple[str, ...]
    reasoning: Mapping[str, Any]
    config_stamp: str
    live_eligible: bool = False

    def __post_init__(self) -> None:
        if self.size_lots < 0:
            raise ValueError(f"size_lots cannot be negative, got {self.size_lots}")
        if self.live_eligible and self.verdict is not Verdict.ENTER:
            # A non-ENTER card can never be live-eligible. the strategy spec
            # section 24: live = (verdict ENTER) AND (tier T1) AND ...
            raise ValueError(f"live_eligible requires verdict ENTER, got {self.verdict}")


# ---------------------------------------------------------------------------
# Orders, fills, positions
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class OrderRequest:
    """ARCHITECTURE.md section 3.5.

    ``strategy_tag`` has no default, by design. SEBI's retail algo framework
    requires unique algo/strategy identification on every order; an untagged
    order is not rejected, it cannot be constructed (GUARDRAILS.md I10).
    """

    instrument: Instrument
    side: Literal["BUY", "SELL"]
    qty: int
    order_type: Literal["LIMIT", "MARKET", "SL", "SL-M"]
    price: float | None
    idempotency_key: str
    strategy_tag: str

    def __post_init__(self) -> None:
        if not self.strategy_tag or not self.strategy_tag.strip():
            raise ValueError("strategy_tag is required on every order (SEBI algo ID; I10)")
        if not self.idempotency_key or not self.idempotency_key.strip():
            raise ValueError("idempotency_key is required on every order")
        if self.qty <= 0:
            raise ValueError(f"qty must be positive, got {self.qty}")
        if self.order_type in ("LIMIT", "SL") and self.price is None:
            raise ValueError(f"{self.order_type} order requires a price")


@dataclass(frozen=True, slots=True)
class OrderAck:
    broker_order_id: str
    state: OrderState
    ts: datetime
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class OrderStatus:
    broker_order_id: str
    state: OrderState
    filled_qty: int
    avg_price: float | None
    ts: datetime
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Fill:
    """Broker truth. The ONLY thing a position may be built from.

    GUARDRAILS.md I6: there is no code path that sets position quantity,
    average price or state from a decision or a signal price.
    """

    fill_id: str
    broker_order_id: str
    instrument: Instrument
    side: Literal["BUY", "SELL"]
    qty: int
    price: float
    ts: datetime
    strategy_tag: str


@dataclass(frozen=True, slots=True)
class Position:
    """Reconstructed from fills only.

    No public mutators exist. ``PositionManager.from_fills()`` (Phase 4) is the
    sole construction path, and a test asserts no other exists.
    """

    instrument: Instrument
    qty: int
    avg_price: float
    #: Largest size ever held. The rupee<->price conversion for the trail is
    #: pinned to this so that booking never moves the stop
    #: (the strategy spec).
    ref_qty: int
    realized_pnl: float
    fills: tuple[Fill, ...]


@dataclass(frozen=True, slots=True)
class BrokerCapabilities:
    """What a broker adapter supports. ARCHITECTURE.md section 3.5."""

    name: str
    supports_modify: bool
    supports_sl_orders: bool
    places_real_orders: bool
