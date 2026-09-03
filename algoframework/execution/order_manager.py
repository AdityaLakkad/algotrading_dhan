"""The order path. The only route to the wire.

ARCHITECTURE.md section 8 closes two defects here structurally:

**A5 — the runner bypassed the risk overlay.** The overlay is a gate *inside*
`place()`. The runner cannot call the broker directly because it is not given
one: `OrderManager` owns the broker and nothing else holds a reference. There is
no argument that skips the gate and no flag that disables it.

**Rule 5 — never assume a sent order didn't fill.** An ack timeout triggers a
status POLL. There is no resubmit path in this file at all; the closest thing is
`chase()`, which modifies an order we already have an id for.

Gate order, hardest first, and every one of them refuses rather than adjusts:

    idempotency  ->  overlay  ->  OPS limiter  ->  broker
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from algoframework.core.clock import Clock
from algoframework.core.contracts import (
    Fill,
    OrderAck,
    OrderRequest,
    OrderState,
    OrderStatus,
)
from algoframework.core.errors import AlgoFrameworkError
from algoframework.execution.broker.base import Broker
from algoframework.execution.ops_limiter import OpsLimiter
from algoframework.risk.capital import ResolvedRisk
from algoframework.risk.overlay import OverlayState
from algoframework.risk.overlay import evaluate as evaluate_overlay

#: PLAN.md Phase 4: "Bounded chase: 3 steps, 0.3% band, then stop."
CHASE_MAX_STEPS = 3
CHASE_BAND_PCT = 0.3
#: How long to wait for an ack before polling status. Never resubmitting.
ACK_TIMEOUT = timedelta(seconds=5)


class OrderRefused(AlgoFrameworkError):
    """The order did not reach the wire, and why."""

    reason = "order_refused"


class DuplicateOrder(OrderRefused):
    reason = "order_duplicate"


#: Terminal states. An order here will not change again.
TERMINAL = frozenset(
    {OrderState.FILLED, OrderState.REJECTED, OrderState.CANCELLED, OrderState.FAILED}
)

#: Permitted transitions. Anything else is a defect, not a broker quirk.
ALLOWED: dict[OrderState, frozenset[OrderState]] = {
    OrderState.SUBMITTED: frozenset(
        {
            OrderState.OPEN,
            OrderState.FILLED,
            OrderState.PARTIAL,
            OrderState.REJECTED,
            OrderState.CANCELLED,
            OrderState.FAILED,
        }
    ),
    OrderState.OPEN: frozenset(
        {OrderState.PARTIAL, OrderState.FILLED, OrderState.CANCELLED, OrderState.FAILED}
    ),
    OrderState.PARTIAL: frozenset(
        {OrderState.PARTIAL, OrderState.FILLED, OrderState.CANCELLED, OrderState.FAILED}
    ),
}


def idempotency_key(
    *,
    strategy_tag: str,
    security_id: str,
    side: str,
    qty: int,
    trade_date: str,
    sequence: int,
) -> str:
    """Deterministic key for one intended order.

    Deterministic so that a retry of the SAME logical order collides and is
    refused, while a genuinely different order does not. `sequence` is what
    makes a deliberate second entry distinguishable from an accidental repeat --
    without it, two legitimate adds would look like a duplicate.
    """
    material = f"{trade_date}|{strategy_tag}|{security_id}|{side}|{qty}|{sequence}"
    return hashlib.sha256(material.encode()).hexdigest()[:24]


@dataclass
class TrackedOrder:
    request: OrderRequest
    broker_order_id: str | None
    state: OrderState
    submitted_at: datetime
    acked_at: datetime | None = None
    transitions: list[tuple[OrderState, datetime, str]] = field(default_factory=list)

    @property
    def latency_ms(self) -> float | None:
        if self.acked_at is None:
            return None
        return (self.acked_at - self.submitted_at).total_seconds() * 1000.0


class OrderManager:
    """Owns the broker. Every order goes through `place()`."""

    def __init__(
        self,
        broker: Broker,
        *,
        clock: Clock,
        limiter: OpsLimiter,
        risk: ResolvedRisk,
        armed: bool = False,
    ) -> None:
        self._broker = broker
        self._clock = clock
        self._limiter = limiter
        self._risk = risk
        self._armed = armed
        self._orders: dict[str, TrackedOrder] = {}
        self._by_key: dict[str, str] = {}

        # A live broker behind a disarmed manager is a configuration error, and
        # it is worth failing at construction rather than at the first order.
        if broker.capabilities().places_real_orders and not armed:
            raise OrderRefused(
                f"broker {broker.name!r} places real orders but the manager is "
                "disarmed. All three arming gates must pass "
                "(GUARDRAILS.md section 2 rule 2).",
                reason="order_broker_armed_mismatch",
            )

    # -- the one path to the wire --------------------------------------

    def place(
        self, req: OrderRequest, overlay_state: OverlayState, *, is_add: bool = False
    ) -> OrderAck:
        """Idempotency -> overlay -> OPS limiter -> broker.

        The overlay check is not optional and takes no bypass argument. This is
        the structural answer to defect A5: there is no way to reach the broker
        that does not pass through here.
        """
        now = self._clock.now()

        # 1. Idempotency, before anything else -- a duplicate must not even
        #    consume rate-limit budget.
        if req.idempotency_key in self._by_key:
            existing = self._by_key[req.idempotency_key]
            raise DuplicateOrder(
                f"idempotency key {req.idempotency_key} already used by order "
                f"{existing}; nothing sent to the wire"
            )

        # 2. Risk overlay. GUARDRAILS.md I7 -- this blocks ORDERS only.
        verdict = evaluate_overlay(overlay_state, self._risk, now=now, is_add=is_add)
        if not verdict.allowed:
            raise OrderRefused(
                "risk overlay refused: " + "; ".join(verdict.reasons),
                reason="order_overlay_blocked",
            )

        # 3. OPS limiter. The last gate before the wire.
        rate = self._limiter.consume()
        if not rate.allowed:
            raise OrderRefused(
                f"OPS limiter refused ({rate.window}); retry after "
                f"{rate.retry_after.total_seconds():.2f}s",
                reason="order_rate_limited",
            )

        # 4. The wire.
        tracked = TrackedOrder(
            request=req, broker_order_id=None, state=OrderState.SUBMITTED, submitted_at=now
        )
        self._by_key[req.idempotency_key] = req.idempotency_key
        self._orders[req.idempotency_key] = tracked

        try:
            ack = self._broker.place(req)
        except AlgoFrameworkError:
            self._transition(tracked, OrderState.FAILED, "broker raised on place")
            raise

        tracked.broker_order_id = ack.broker_order_id
        tracked.acked_at = ack.ts
        self._transition(tracked, ack.state, "broker ack")
        return ack

    # -- ack timeout: POLL, never resubmit ------------------------------

    def resolve_ack_timeout(self, key: str) -> OrderStatus:
        """An order we did not hear back about. Poll it.

        GUARDRAILS.md section 2 rule 5: **never assume a sent order didn't
        fill.** There is deliberately no resubmit here and no code path that
        creates a second order from the same intent -- the idempotency key
        would refuse it anyway, which is the belt to this braces.
        """
        tracked = self._require(key)
        if tracked.broker_order_id is None:
            raise OrderRefused(
                f"order {key} has no broker id; it may or may not have reached the "
                "exchange. Reconcile against broker fills before acting.",
                reason="order_no_broker_id",
            )
        status = self._broker.order_status(tracked.broker_order_id)
        self._transition(tracked, status.state, "status poll after ack timeout")
        return status

    def ack_overdue(self, key: str, *, timeout: timedelta = ACK_TIMEOUT) -> bool:
        tracked = self._require(key)
        if tracked.acked_at is not None:
            return False
        return (self._clock.now() - tracked.submitted_at) > timeout

    # -- bounded chase ---------------------------------------------------

    def chase(self, key: str, *, reference_price: float, step: int) -> OrderAck:
        """Improve a resting limit order. Bounded: 3 steps, 0.3% band.

        Bounded because an unbounded chase follows the market away from you and
        turns a limit order into a market order at the worst possible price.
        """
        if step > CHASE_MAX_STEPS:
            raise OrderRefused(
                f"chase exhausted after {CHASE_MAX_STEPS} steps; stop, do not follow",
                reason="order_chase_exhausted",
            )
        tracked = self._require(key)
        if tracked.state in TERMINAL:
            raise OrderRefused(
                f"order {key} is {tracked.state.value}; nothing to chase",
                reason="order_terminal",
            )
        if tracked.broker_order_id is None:
            raise OrderRefused(f"order {key} has no broker id", reason="order_no_broker_id")

        band = reference_price * CHASE_BAND_PCT / 100.0
        fraction = step / CHASE_MAX_STEPS
        new_price = (
            reference_price + band * fraction
            if tracked.request.side == "BUY"
            else reference_price - band * fraction
        )
        return self._broker.modify(tracked.broker_order_id, price=round(new_price, 2))

    # -- state machine ---------------------------------------------------

    def _transition(self, order: TrackedOrder, to: OrderState, why: str) -> None:
        if to == order.state:
            order.transitions.append((to, self._clock.now(), why))
            return
        allowed = ALLOWED.get(order.state, frozenset())
        if to not in allowed:
            raise OrderRefused(
                f"illegal transition {order.state.value} -> {to.value} for "
                f"{order.request.idempotency_key}",
                reason="order_illegal_transition",
            )
        order.state = to
        order.transitions.append((to, self._clock.now(), why))

    def _require(self, key: str) -> TrackedOrder:
        tracked = self._orders.get(key)
        if tracked is None:
            raise OrderRefused(f"unknown order {key}", reason="order_unknown")
        return tracked

    # -- read-only -------------------------------------------------------

    def get(self, key: str) -> TrackedOrder:
        return self._require(key)

    def fills_since(self, since: datetime) -> tuple[Fill, ...]:
        """Broker truth, read-only. The A5 barrier is on `place()`, not reads.

        The runtime needs fills to advance strategy state (`on_fill`) and to
        persist the execution trail. Reconciliation reads `broker.fills` the
        same way. Neither can reach the wire through this, and no accessor here
        returns the broker itself.
        """
        return self._broker.fills(since)

    def open_orders(self) -> tuple[TrackedOrder, ...]:
        return tuple(o for o in self._orders.values() if o.state not in TERMINAL)

    def all_orders(self) -> tuple[TrackedOrder, ...]:
        return tuple(self._orders.values())

    @property
    def armed(self) -> bool:
        return self._armed
