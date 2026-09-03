"""PaperBroker: live prices, simulated fills. The default broker.

ARCHITECTURE.md section 2: "live prices, simulated fills at ref +/- 0.05%".
GUARDRAILS.md section 3: PaperBroker is the DEFAULT; `DhanBroker` requires all
three arming gates.

**Fills are simulated, prices are not.** The reference price comes from the real
snapshot, so paper P&L reflects the market that actually existed. The 0.05%
slippage is a deliberate pessimism: filling at the exact mid would flatter every
paper result and the soak would measure a system that does not exist.

This broker never touches the network. `places_real_orders` is False, and the
runtime asserts that before arming.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from datetime import datetime

from algoframework.core.clock import Clock
from algoframework.core.contracts import (
    BrokerCapabilities,
    Fill,
    OrderAck,
    OrderRequest,
    OrderState,
    OrderStatus,
    Position,
)
from algoframework.core.errors import AlgoFrameworkError

#: ARCHITECTURE.md section 2. Applied against the caller's reference price,
#: always in the direction that costs money.
SLIPPAGE_PCT = 0.05


class PaperBrokerError(AlgoFrameworkError):
    reason = "paper_broker"


@dataclass
class _PaperOrder:
    request: OrderRequest
    state: OrderState
    filled_qty: int
    avg_price: float | None
    submitted_at: datetime


class PaperBroker:
    """Simulated broker. Deterministic given a clock and reference prices."""

    name = "paper"

    def __init__(self, *, clock: Clock, slippage_pct: float = SLIPPAGE_PCT) -> None:
        self._clock = clock
        self._slippage_pct = slippage_pct
        self._orders: dict[str, _PaperOrder] = {}
        self._fills: list[Fill] = []
        self._ids = itertools.count(1)
        #: security_id -> last known reference price, set by the runtime from
        #: the snapshot. Without one, an order REFUSES rather than inventing a
        #: fill price (GUARDRAILS.md section 0).
        self._reference: dict[str, float] = {}

    # -- wiring --------------------------------------------------------

    def set_reference_price(self, security_id: str, price: float) -> None:
        """Feed the real market price for an instrument."""
        if price <= 0:
            raise PaperBrokerError(f"non-positive reference price for {security_id}: {price}")
        self._reference[security_id] = price

    def capabilities(self) -> BrokerCapabilities:
        return BrokerCapabilities(
            name=self.name,
            supports_modify=True,
            supports_sl_orders=True,
            places_real_orders=False,
        )

    # -- order path ----------------------------------------------------

    def _fill_price(self, req: OrderRequest) -> float:
        """Reference +/- slippage, always against us.

        A BUY fills above the reference, a SELL below. Simulating a fill at the
        reference itself would make every paper result optimistic by exactly the
        thing that most often turns a paper edge into a live loss.
        """
        reference = self._reference.get(req.instrument.security_id)
        if reference is None:
            raise PaperBrokerError(
                f"no reference price for {req.instrument.security_id}; refusing to "
                "invent a fill price",
                reason="paper_no_reference",
            )
        if req.order_type == "LIMIT" and req.price is not None:
            reference = req.price
        adjustment = reference * self._slippage_pct / 100.0
        return reference + adjustment if req.side == "BUY" else reference - adjustment

    def place(self, req: OrderRequest) -> OrderAck:
        """Accept and fill immediately at the simulated price."""
        broker_order_id = f"PAPER-{next(self._ids):06d}"
        now = self._clock.now()
        price = self._fill_price(req)

        self._orders[broker_order_id] = _PaperOrder(
            request=req,
            state=OrderState.FILLED,
            filled_qty=req.qty,
            avg_price=price,
            submitted_at=now,
        )
        self._fills.append(
            Fill(
                fill_id=f"{broker_order_id}-F1",
                broker_order_id=broker_order_id,
                instrument=req.instrument,
                side=req.side,
                qty=req.qty,
                price=price,
                ts=now,
                strategy_tag=req.strategy_tag,
            )
        )
        return OrderAck(
            broker_order_id=broker_order_id,
            state=OrderState.FILLED,
            ts=now,
            raw={"simulated": True, "reference_slippage_pct": self._slippage_pct},
        )

    def modify(self, oid: str, **kw: object) -> OrderAck:
        order = self._require(oid)
        return OrderAck(broker_order_id=oid, state=order.state, ts=self._clock.now(), raw=dict(kw))

    def cancel(self, oid: str) -> OrderAck:
        order = self._require(oid)
        if order.state is OrderState.FILLED:
            raise PaperBrokerError(f"{oid} already filled; cannot cancel", reason="paper_filled")
        order.state = OrderState.CANCELLED
        return OrderAck(broker_order_id=oid, state=order.state, ts=self._clock.now())

    def order_status(self, oid: str) -> OrderStatus:
        order = self._require(oid)
        return OrderStatus(
            broker_order_id=oid,
            state=order.state,
            filled_qty=order.filled_qty,
            avg_price=order.avg_price,
            ts=self._clock.now(),
        )

    def _require(self, oid: str) -> _PaperOrder:
        order = self._orders.get(oid)
        if order is None:
            raise PaperBrokerError(f"unknown order {oid}", reason="paper_unknown_order")
        return order

    # -- broker truth --------------------------------------------------

    def fills(self, since: datetime) -> tuple[Fill, ...]:
        return tuple(f for f in self._fills if f.ts >= since)

    def positions(self) -> tuple[Position, ...]:
        """Rebuilt from this broker's own fills, exactly as the real one is.

        Deliberately NOT tracked separately: if PaperBroker maintained its own
        position ledger, the reconciliation drill would be testing agreement
        between two of our own structures instead of against broker truth.
        """
        from algoframework.execution.position_manager import PositionManager

        by_instrument: dict[str, list[Fill]] = {}
        for fill in self._fills:
            by_instrument.setdefault(fill.instrument.security_id, []).append(fill)
        return tuple(
            position
            for fills in by_instrument.values()
            if (position := PositionManager.from_fills(tuple(fills))) is not None
        )
