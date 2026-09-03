"""A4 -- versioned migrations applied at startup."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from algoframework.core.errors import MigrationError
from algoframework.persistence.migrations_runner import (
    MIGRATIONS_DIR,
    connect,
    current_version,
    discover,
    migrate,
)

EXPECTED_TABLES = {
    "sessions",
    "snapshots",
    "decisions",
    "orders",
    "order_transitions",
    "fills",
    "positions",
    "outcomes",
    "audit",
    "heartbeats",
    "errors",
}


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_empty_db_reaches_current_schema(tmp_path: Path) -> None:
    """PLAN.md Phase 0 acceptance: empty DB -> current schema."""
    conn = connect(tmp_path / "new.db")
    assert _tables(conn) >= EXPECTED_TABLES
    assert current_version(conn) == len(discover())


def test_old_db_migrates_with_no_data_loss(tmp_path: Path) -> None:
    """PLAN.md Phase 0 acceptance: old DB -> current, no data loss.

    Simulates the A4 scenario: a database that predates the migration runner.
    """
    db = tmp_path / "old.db"
    legacy = sqlite3.connect(db)
    legacy.execute("CREATE TABLE legacy_notes (id INTEGER PRIMARY KEY, note TEXT)")
    legacy.execute("INSERT INTO legacy_notes (note) VALUES ('pre-existing row')")
    legacy.commit()
    legacy.close()

    conn = connect(db)
    assert _tables(conn) >= EXPECTED_TABLES
    rows = conn.execute("SELECT note FROM legacy_notes").fetchall()
    assert rows == [("pre-existing row",)]


def test_migration_is_idempotent(tmp_path: Path) -> None:
    """Re-running must apply nothing. A4 was a crash on the second run."""
    conn = connect(tmp_path / "t.db")
    assert migrate(conn) == ()
    assert migrate(conn) == ()


def test_editing_an_applied_migration_is_refused(tmp_path: Path) -> None:
    """GUARDRAILS.md section 5: never edit schema in place; write a migration."""
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "0001_init.sql").write_text("CREATE TABLE a (x INTEGER);")

    db = tmp_path / "t.db"
    conn = sqlite3.connect(db, isolation_level=None)
    migrate(conn, directory=migrations)

    (migrations / "0001_init.sql").write_text("CREATE TABLE a (x INTEGER, y INTEGER);")
    with pytest.raises(MigrationError, match="modified since it was applied"):
        migrate(conn, directory=migrations)


def test_misnamed_migration_is_an_error_not_a_skip(tmp_path: Path) -> None:
    """A silently ignored migration is A4 in a new costume."""
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "0001_init.sql").write_text("CREATE TABLE a (x INTEGER);")
    (migrations / "add_index.sql").write_text("CREATE INDEX i ON a(x);")
    with pytest.raises(MigrationError, match="does not match"):
        discover(migrations)


def test_version_gaps_are_refused(tmp_path: Path) -> None:
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "0001_init.sql").write_text("CREATE TABLE a (x INTEGER);")
    (migrations / "0003_later.sql").write_text("CREATE TABLE b (x INTEGER);")
    with pytest.raises(MigrationError, match="contiguous"):
        discover(migrations)


def test_failed_migration_rolls_back(tmp_path: Path) -> None:
    """A half-applied schema is worse than none."""
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "0001_bad.sql").write_text(
        "CREATE TABLE good (x INTEGER);\nCREATE TABLE good (x INTEGER);"
    )
    conn = sqlite3.connect(tmp_path / "t.db", isolation_level=None)
    with pytest.raises(MigrationError):
        migrate(conn, directory=migrations)
    assert current_version(conn) == 0


# --- append-only, enforced by the database --------------------------------


def _seed_session(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO sessions (session_id, trade_date, underlying, config_stamp, mode, started_at)"
        " VALUES ('s1', '2026-08-26', 'NIFTY', 'abc12345', 'paper', '2026-08-26T09:15:00+05:30')"
    )
    conn.execute(
        "INSERT INTO snapshots (snapshot_id, session_id, config_stamp, ts, underlying, spot,"
        " market_mode, payload, payload_sha256, created_at) VALUES"
        " ('snap1','s1','abc12345','2026-08-26T10:15:00+05:30','NIFTY',24330.0,'normal',"
        " X'00','sha','2026-08-26T10:15:00+05:30')"
    )
    conn.execute(
        "INSERT INTO decisions (decision_id, session_id, snapshot_id, config_stamp, ts,"
        " verdict, reasoning, created_at) VALUES"
        " ('d1','s1','snap1','abc12345','2026-08-26T10:15:00+05:30','skip','{}',"
        " '2026-08-26T10:15:00+05:30')"
    )


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE decisions SET verdict='enter' WHERE decision_id='d1'",
        "DELETE FROM decisions WHERE decision_id='d1'",
        "UPDATE snapshots SET spot=1.0 WHERE snapshot_id='snap1'",
        "DELETE FROM snapshots WHERE snapshot_id='snap1'",
    ],
)
def test_append_only_tables_refuse_mutation(tmp_path: Path, statement: str) -> None:
    """GUARDRAILS.md section 2 rule 9. Corrections are new rows."""
    conn = connect(tmp_path / "t.db")
    _seed_session(conn)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute(statement)


def test_a_skip_card_is_persisted_like_any_other(tmp_path: Path) -> None:
    """the strategy spec: a SKIP is evidence, and is logged in full."""
    conn = connect(tmp_path / "t.db")
    _seed_session(conn)
    row = conn.execute("SELECT verdict FROM decisions WHERE decision_id='d1'").fetchone()
    assert row == ("skip",)


def test_every_table_carries_config_stamp(tmp_path: Path) -> None:
    """GUARDRAILS.md I8: the stamp is the cohort boundary, on every row."""
    conn = connect(tmp_path / "t.db")
    for table in EXPECTED_TABLES:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        assert "config_stamp" in cols, f"{table} has no config_stamp"


def test_migrations_dir_has_exactly_the_expected_files() -> None:
    found = discover(MIGRATIONS_DIR)
    assert [m.version for m in found] == list(range(1, len(found) + 1))
