"""Versioned schema migrations, applied at startup.

ARCHITECTURE.md section 8, defect **A4**: the 2.0.1 build had no migration
runner and crashed mid-scan against any pre-existing DB. Crashing mid-scan is
the good outcome; the bad one is a partially-written schema that appears to
work.

Design:
  * Migrations are plain ``.sql`` files named ``NNNN_description.sql``, applied
    in numeric order. SQL rather than Python because the schema is the thing a
    human needs to read during an incident.
  * Each is applied inside a transaction and recorded in ``schema_migrations``
    with the sha256 of its text. Re-applying is impossible; ALTERING an
    already-applied file is detected (the checksum changes) and refused.
  * GUARDRAILS.md section 5: "never edit schema.sql in place". The checksum
    check is what makes that rule enforceable rather than aspirational.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from algoframework.core.errors import MigrationError

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
_NAME_RE = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")

_BOOTSTRAP = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    checksum    TEXT NOT NULL,
    applied_at  TEXT NOT NULL
);
"""


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    path: Path
    sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()


def discover(directory: Path = MIGRATIONS_DIR) -> tuple[Migration, ...]:
    """All migrations on disk, in version order.

    A filename that does not match the pattern is an error, not something to
    skip: a migration silently ignored because of a typo is exactly the A4
    failure mode in a new costume.
    """
    if not directory.is_dir():
        raise MigrationError(f"migrations directory not found: {directory}")

    found: dict[int, Migration] = {}
    for path in sorted(directory.iterdir()):
        if path.name.startswith(".") or path.is_dir():
            continue
        match = _NAME_RE.match(path.name)
        if match is None:
            raise MigrationError(
                f"{path.name!r} does not match NNNN_description.sql; "
                "rename it or move it out of the migrations directory"
            )
        version = int(match.group(1))
        if version in found:
            raise MigrationError(f"duplicate migration version {version:04d}")
        found[version] = Migration(
            version=version,
            name=match.group(2),
            path=path,
            sql=path.read_text(encoding="utf-8"),
        )

    ordered = tuple(found[v] for v in sorted(found))
    for expected, migration in enumerate(ordered, start=1):
        if migration.version != expected:
            raise MigrationError(
                f"migration versions must be contiguous from 0001; "
                f"expected {expected:04d}, found {migration.version:04d}"
            )
    return ordered


def applied_versions(conn: sqlite3.Connection) -> dict[int, tuple[str, str]]:
    """version -> (name, checksum) for everything already applied."""
    conn.executescript(_BOOTSTRAP)
    rows = conn.execute("SELECT version, name, checksum FROM schema_migrations").fetchall()
    return {int(r[0]): (str(r[1]), str(r[2])) for r in rows}


def current_version(conn: sqlite3.Connection) -> int:
    """Highest applied version, or 0 for an empty database."""
    applied = applied_versions(conn)
    if not applied:
        return 0
    return max(applied)


def migrate(conn: sqlite3.Connection, *, directory: Path = MIGRATIONS_DIR) -> tuple[int, ...]:
    """Bring ``conn`` to the current schema. Returns the versions applied.

    Empty DB -> current schema. Old DB -> current schema, no data loss: each
    migration only adds, and the append-only triggers make destructive
    migrations fail loudly if anyone writes one.
    """
    migrations = discover(directory)
    applied = applied_versions(conn)

    for migration in migrations:
        if migration.version not in applied:
            continue
        name, checksum = applied[migration.version]
        if checksum != migration.checksum:
            raise MigrationError(
                f"migration {migration.version:04d}_{name} has been modified since it was "
                "applied (checksum mismatch). GUARDRAILS.md section 5: write a new "
                "migration; never edit an applied one in place."
            )

    newly_applied: list[int] = []
    for migration in migrations:
        if migration.version in applied:
            continue
        try:
            with conn:
                conn.executescript(migration.sql)
                conn.execute(
                    "INSERT INTO schema_migrations (version, name, checksum, applied_at) "
                    "VALUES (?, ?, ?, datetime('now'))",
                    (migration.version, migration.name, migration.checksum),
                )
        except sqlite3.Error as exc:
            raise MigrationError(
                f"migration {migration.version:04d}_{migration.name} failed: {exc}"
            ) from exc
        newly_applied.append(migration.version)

    return tuple(newly_applied)


def connect(db_path: Path | str, *, migrate_on_open: bool = True) -> sqlite3.Connection:
    """Open a database with the settings this system needs, and migrate it.

    ``foreign_keys`` is ON because the FKs encode real invariants (a decision
    without its snapshot is unreplayable). WAL is on because the feed thread
    must never block on a reader (WORKFLOW.md section 6: "one slow DB write on
    the hot path costs more than every micro-optimization combined").
    """
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    if migrate_on_open:
        migrate(conn)
    return conn
