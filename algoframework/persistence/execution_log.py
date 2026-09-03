"""Orders, fills and positions -- the execution trail.

The sibling of `DecisionLog`. `decisions` + `snapshots` record what the strategy
decided; this records what the market did back. Without it a paper session's
orders execute (the `PaperBroker` fills them) but leave no row to walk
afterwards, so paper P&L cannot be reconstructed (docs/FINDINGS.md F-106).

All three tables are append-only. A position is written as a NEW row each time
it changes, never updated in place -- the history is the point, and
`idx_positions_session_ts` reads it back in order.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from algoframework.core.contracts import Fill, Position
from algoframework.execution.order_manager import TrackedOrder


def _iso(value: datetime) -> str:
    return value.isoformat()


class ExecutionLog:
    """Writes the `orders`, `order_transitions`, `fills` and `positions` tables."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def persist_order(
        self,
        tracked: TrackedOrder,
        *,
        order_id: str,
        session_id: str,
        decision_id: str | None,
        config_stamp: str,
        ack_raw: dict[str, object] | None = None,
    ) -> str:
        """Insert the order and its transitions. Idempotent on `order_id`.

        `INSERT OR IGNORE` because a single logical order may be handed to the
        sink more than once (a later fill on the same order); the row is written
        on the first sighting and the transitions are refreshed each time.
        """
        req = tracked.request
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO orders (order_id, session_id, decision_id, config_stamp,"
            " idempotency_key, strategy_tag, broker_order_id, security_id, side, qty,"
            " order_type, price, state, submitted_at, acked_at, latency_ms, request_json,"
            " ack_json, created_at)"
            " VALUES (" + ",".join("?" * 19) + ")",
            (
                order_id,
                session_id,
                decision_id,
                config_stamp,
                req.idempotency_key,
                req.strategy_tag,
                tracked.broker_order_id,
                req.instrument.security_id,
                req.side,
                req.qty,
                req.order_type,
                req.price,
                tracked.state.value,
                _iso(tracked.submitted_at),
                _iso(tracked.acked_at) if tracked.acked_at else None,
                tracked.latency_ms,
                json.dumps(
                    {
                        "security_id": req.instrument.security_id,
                        "symbol": req.instrument.symbol,
                        "side": req.side,
                        "qty": req.qty,
                        "order_type": req.order_type,
                        "price": req.price,
                        "strategy_tag": req.strategy_tag,
                        "idempotency_key": req.idempotency_key,
                    }
                ),
                json.dumps(ack_raw or {}),
                _iso(tracked.submitted_at),
            ),
        )
        # State column reflects the latest known state even on a repeat sighting.
        self._conn.execute(
            "UPDATE orders SET state = ?, broker_order_id = ?, acked_at = ?, latency_ms = ?"
            " WHERE order_id = ?",
            (
                tracked.state.value,
                tracked.broker_order_id,
                _iso(tracked.acked_at) if tracked.acked_at else None,
                tracked.latency_ms,
                order_id,
            ),
        )
        if cur.rowcount == 1:  # first sighting only -- transitions are not append-safe
            for to_state, ts, detail in tracked.transitions:
                self._conn.execute(
                    "INSERT INTO order_transitions (order_id, config_stamp, from_state, to_state,"
                    " ts, detail) VALUES (?,?,?,?,?,?)",
                    (order_id, config_stamp, None, to_state.value, _iso(ts), detail),
                )
        return order_id

    def persist_fill(
        self,
        fill: Fill,
        *,
        session_id: str,
        order_id: str | None,
        config_stamp: str,
    ) -> str:
        self._conn.execute(
            "INSERT OR IGNORE INTO fills (fill_id, session_id, order_id, config_stamp,"
            " broker_order_id, security_id, strategy_tag, side, qty, price, ts, raw_json,"
            " created_at) VALUES (" + ",".join("?" * 13) + ")",
            (
                fill.fill_id,
                session_id,
                order_id,
                config_stamp,
                fill.broker_order_id,
                fill.instrument.security_id,
                fill.strategy_tag,
                fill.side,
                fill.qty,
                fill.price,
                _iso(fill.ts),
                None,
                _iso(fill.ts),
            ),
        )
        return fill.fill_id

    def persist_position(
        self,
        position: Position,
        *,
        session_id: str,
        config_stamp: str,
        ts: datetime,
        reason: str,
    ) -> None:
        """Append a position row. One per change; never an in-place update."""
        self._conn.execute(
            "INSERT INTO positions (session_id, config_stamp, security_id, qty, avg_price,"
            " ref_qty, realized_pnl, trail_sl, structural_sl, effective_sl, ts, reason)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                session_id,
                config_stamp,
                position.instrument.security_id,
                position.qty,
                position.avg_price,
                position.ref_qty,
                position.realized_pnl,
                None,
                None,
                None,
                _iso(ts),
                reason,
            ),
        )

    # -- read-back (for summaries and tests) --------------------------------

    def order_count(self, session_id: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM orders WHERE session_id = ?", (session_id,)
        ).fetchone()
        return int(row[0])

    def fill_count(self, session_id: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM fills WHERE session_id = ?", (session_id,)
        ).fetchone()
        return int(row[0])

    def position_rows(self, session_id: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM positions WHERE session_id = ?", (session_id,)
        ).fetchone()
        return int(row[0])
