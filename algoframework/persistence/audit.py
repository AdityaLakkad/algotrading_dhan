"""Hash-chained, append-only audit log. Five-year retention.

GUARDRAILS.md section 6: SEBI requires 5-year audit retention, and section 2
rule 9 makes the table append-only. Each row carries the previous row's hash,
so **a tampered or deleted row is detectable** rather than merely discouraged.

Append-only is already enforced by database trigger (migration 0001). The chain
adds the property a trigger cannot: it makes an edit made *outside* the
application -- by someone with a sqlite3 prompt -- visible after the fact.

The chain covers the fields that matter for reconstruction: sequence, session,
stamp, timestamp, event type and payload. Changing any of them breaks
verification at that row and every row after it.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime
from typing import Any

from algoframework.core.errors import AuditChainError

#: The chain's anchor. The first row's prev_hash.
GENESIS = "0" * 64


def row_hash(
    *,
    seq: int,
    session_id: str | None,
    config_stamp: str,
    ts: str,
    event_type: str,
    payload: str,
    prev_hash: str,
) -> str:
    """Hash one row, including its predecessor's hash.

    Field order is fixed and separators are explicit so the digest cannot change
    because a serialiser changed its mind about spacing.
    """
    material = "\x1f".join(
        [str(seq), session_id or "", config_stamp, ts, event_type, payload, prev_hash]
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class AuditLog:
    """Append-only writer and verifier over the `audit` table."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def _last(self) -> tuple[int, str]:
        row = self._conn.execute(
            "SELECT seq, row_hash FROM audit ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return 0, GENESIS
        return int(row[0]), str(row[1])

    def append(
        self,
        *,
        event_type: str,
        payload: dict[str, Any],
        config_stamp: str,
        ts: datetime,
        session_id: str | None = None,
    ) -> str:
        """Append one event and return its hash.

        The payload is serialised with sorted keys so that the same event always
        hashes identically -- otherwise dict ordering would make verification
        depend on the interpreter.
        """
        last_seq, prev = self._last()
        seq = last_seq + 1
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        stamp_ts = ts.isoformat()

        digest = row_hash(
            seq=seq,
            session_id=session_id,
            config_stamp=config_stamp,
            ts=stamp_ts,
            event_type=event_type,
            payload=body,
            prev_hash=prev,
        )
        self._conn.execute(
            "INSERT INTO audit (seq, session_id, config_stamp, ts, event_type, payload,"
            " prev_hash, row_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (seq, session_id, config_stamp, stamp_ts, event_type, body, prev, digest),
        )
        return digest

    def verify(self) -> None:
        """Walk the chain. Raises at the first row that does not verify.

        Two failures are distinguished because they mean different things: a
        broken LINK means a row was inserted or deleted; a broken HASH means a
        row's contents were edited in place.
        """
        prev = GENESIS
        rows = self._conn.execute(
            "SELECT seq, session_id, config_stamp, ts, event_type, payload, prev_hash,"
            " row_hash FROM audit ORDER BY seq"
        ).fetchall()

        for expected_seq, row in enumerate(rows, start=1):
            seq, session_id, stamp, ts, event_type, payload, stored_prev, stored_hash = row

            if int(seq) != expected_seq:
                raise AuditChainError(
                    f"audit sequence gap: expected {expected_seq}, found {seq}. "
                    "A row was deleted or inserted."
                )
            if stored_prev != prev:
                raise AuditChainError(
                    f"audit chain broken at seq {seq}: prev_hash does not match the "
                    "previous row's hash."
                )
            recomputed = row_hash(
                seq=int(seq),
                session_id=session_id,
                config_stamp=stamp,
                ts=ts,
                event_type=event_type,
                payload=payload,
                prev_hash=stored_prev,
            )
            if recomputed != stored_hash:
                raise AuditChainError(
                    f"audit row {seq} was modified: recomputed hash does not match the stored one."
                )
            prev = str(stored_hash)

    def height(self) -> int:
        return self._last()[0]
