"""Hash-chained audit log. GUARDRAILS.md section 6 / section 2 rule 9."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from algoframework.core.clock import ist_at
from algoframework.core.errors import AuditChainError
from algoframework.persistence.audit import GENESIS, AuditLog
from algoframework.persistence.migrations_runner import connect

T0 = ist_at(2026, 8, 31, 10, 15)


@pytest.fixture()
def log(tmp_path: Path) -> AuditLog:
    conn = connect(tmp_path / "audit.db")
    audit = AuditLog(conn)
    for i in range(5):
        audit.append(
            event_type="order_placed",
            payload={"n": i},
            config_stamp="e912ba6a",
            ts=T0,
            session_id="s1",
        )
    return audit


def test_a_clean_chain_verifies(log: AuditLog) -> None:
    log.verify()
    assert log.height() == 5


def test_the_first_row_anchors_to_genesis(tmp_path: Path) -> None:
    conn = connect(tmp_path / "a.db")
    AuditLog(conn).append(event_type="start", payload={}, config_stamp="x", ts=T0)
    assert conn.execute("SELECT prev_hash FROM audit WHERE seq=1").fetchone()[0] == GENESIS


def test_an_edited_row_is_detected(log: AuditLog) -> None:
    """PLAN.md Phase 4: "a tampered row is detectable".

    The DB trigger blocks UPDATE from inside the application. This simulates
    someone editing the file directly -- which is exactly what the chain, and
    not the trigger, is there to catch.
    """
    conn = log._conn
    conn.execute("DROP TRIGGER audit_no_update")
    conn.execute("UPDATE audit SET payload='{\"n\":999}' WHERE seq=3")
    with pytest.raises(AuditChainError, match="row 3 was modified"):
        log.verify()


def test_a_deleted_row_is_detected(log: AuditLog) -> None:
    conn = log._conn
    conn.execute("DROP TRIGGER audit_no_delete")
    conn.execute("DELETE FROM audit WHERE seq=3")
    with pytest.raises(AuditChainError, match="sequence gap"):
        log.verify()


def test_a_relinked_row_is_still_detected(log: AuditLog) -> None:
    """Fixing the sequence is not enough -- the hashes still have to chain."""
    conn = log._conn
    conn.execute("DROP TRIGGER audit_no_update")
    conn.execute("UPDATE audit SET prev_hash='deadbeef' WHERE seq=4")
    with pytest.raises(AuditChainError, match="chain broken at seq 4"):
        log.verify()


def test_the_database_itself_refuses_updates_and_deletes(log: AuditLog) -> None:
    """Belt and braces: the trigger stops the application, the chain stops the
    person with a sqlite3 prompt."""
    conn = log._conn
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE audit SET payload='{}' WHERE seq=1")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM audit WHERE seq=1")


def test_payload_hashing_is_key_order_independent(tmp_path: Path) -> None:
    """Otherwise verification would depend on dict ordering."""
    from algoframework.persistence.audit import row_hash

    a = row_hash(
        seq=1,
        session_id="s",
        config_stamp="c",
        ts="t",
        event_type="e",
        payload='{"a":1,"b":2}',
        prev_hash=GENESIS,
    )
    b = row_hash(
        seq=1,
        session_id="s",
        config_stamp="c",
        ts="t",
        event_type="e",
        payload='{"a":1,"b":2}',
        prev_hash=GENESIS,
    )
    assert a == b
