"""The Broker protocol. Paper, live and backtest differ only here.

ARCHITECTURE.md section 1: "Backtest, paper and live are the same system with
different adapters at each end." This is the far end.

Every method takes or returns a frozen contract, so an adapter cannot smuggle
broker-specific state into the rest of the system. `PaperBroker` and
`DhanBroker` are interchangeable from the order manager's point of view, and
the order manager is the only thing that talks to either.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from algoframework.core.contracts import (
    BrokerCapabilities,
    Fill,
    OrderAck,
    OrderRequest,
    OrderStatus,
    Position,
)


@runtime_checkable
class Broker(Protocol):
    """ARCHITECTURE.md section 3.5."""

    name: str

    def capabilities(self) -> BrokerCapabilities:
        """What this adapter supports, declared honestly.

        `places_real_orders` is the field that matters: the runtime asserts it
        is False unless all three arming gates passed.
        """
        ...

    def place(self, req: OrderRequest) -> OrderAck: ...

    def modify(self, oid: str, **kw: object) -> OrderAck: ...

    def cancel(self, oid: str) -> OrderAck: ...

    def order_status(self, oid: str) -> OrderStatus:
        """Poll one order.

        This exists because of GUARDRAILS.md section 2 rule 5: after an ack
        timeout you poll status, you NEVER blindly resubmit. An unanswered
        `place` may well have filled.
        """
        ...

    def positions(self) -> tuple[Position, ...]:
        """Broker truth. The reconciler compares local state against this."""
        ...

    def fills(self, since: datetime) -> tuple[Fill, ...]:
        """Broker truth. The ONLY thing a position may be built from (I6)."""
        ...
