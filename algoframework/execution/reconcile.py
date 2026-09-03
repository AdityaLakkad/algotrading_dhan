"""Reconciliation against broker truth. Startup and every 60s.

GUARDRAILS.md section 4: "Local state disagreeing with broker state **halts
orders and alerts**." Not "logs a warning and carries on" -- a disagreement
means one of the two is wrong about what you own, and placing another order
while that is true is how a hedge becomes a naked position.

PLAN.md Phase 4 drill: kill the process mid-position, restart, and the position
must rebuild from **broker fills** -- never from local notes about what we
intended (GUARDRAILS.md I6).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from algoframework.core.contracts import Fill, Position
from algoframework.execution.broker.base import Broker
from algoframework.execution.position_manager import PositionManager

#: GUARDRAILS.md section 4.
RECONCILE_INTERVAL = timedelta(seconds=60)


@dataclass(frozen=True, slots=True)
class Discrepancy:
    security_id: str
    local_qty: int
    broker_qty: int
    detail: str


@dataclass(frozen=True, slots=True)
class ReconcileResult:
    agreed: bool
    positions: tuple[Position, ...]
    discrepancies: tuple[Discrepancy, ...]
    checked_at: datetime

    @property
    def must_halt_orders(self) -> bool:
        """Any disagreement halts. There is no 'small' discrepancy in a position."""
        return not self.agreed


def rebuild_from_broker(broker: Broker, *, since: datetime) -> tuple[Position, ...]:
    """Reconstruct every position from broker fills.

    This is the restart path. It reads fills, not our own records, which is why
    a crash mid-position is recoverable: the exchange remembers even when we do
    not.
    """
    fills = broker.fills(since)
    by_instrument: dict[str, list[Fill]] = {}
    for fill in fills:
        by_instrument.setdefault(fill.instrument.security_id, []).append(fill)
    return tuple(
        position
        for group in by_instrument.values()
        if (position := PositionManager.from_fills(tuple(group))) is not None
    )


def reconcile(
    local: tuple[Position, ...], broker: Broker, *, now: datetime, since: datetime
) -> ReconcileResult:
    """Compare local positions against broker truth.

    Compares QUANTITY, not average price: prices can differ legitimately
    (rounding, fee treatment), but a quantity mismatch is unambiguous and is
    the thing that makes the next order dangerous.
    """
    truth = {p.instrument.security_id: p for p in broker.positions()}
    ours = {p.instrument.security_id: p for p in local}

    discrepancies: list[Discrepancy] = []
    for security_id in sorted(set(truth) | set(ours)):
        # Absent means FLAT here, which is a real quantity of zero rather than
        # a missing value -- "the broker reports no position" is information,
        # not an unknown. Written out so the distinction is visible (I4).
        broker_qty = 0
        if (broker_pos := truth.get(security_id)) is not None:
            broker_qty = broker_pos.qty
        local_qty = 0
        if (local_pos := ours.get(security_id)) is not None:
            local_qty = local_pos.qty
        if broker_qty != local_qty:
            if security_id not in ours:
                detail = "broker holds a position we do not know about"
            elif security_id not in truth:
                detail = "we hold a position the broker does not report"
            else:
                detail = "quantity mismatch"
            discrepancies.append(Discrepancy(security_id, local_qty, broker_qty, detail))

    del since  # kept in the signature: callers pass it for rebuild_from_broker
    return ReconcileResult(
        agreed=not discrepancies,
        positions=tuple(truth.values()),
        discrepancies=tuple(discrepancies),
        checked_at=now,
    )
