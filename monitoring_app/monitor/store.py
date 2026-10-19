"""Today-only persistence: one SQLite file and one baseline file per day.

At start-up (and when the date rolls over) every file from any other day is
deleted, so the history screen always starts fresh each morning.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

from .models import DayBaseline

_DAY_FILE = re.compile(r"^(monitor|baseline)_(\d{8})\.(db|db-wal|db-shm|json)$")


def db_path(data_dir: Path, day: date) -> Path:
    return data_dir / f"monitor_{day:%Y%m%d}.db"


def baseline_path(data_dir: Path, day: date) -> Path:
    return data_dir / f"baseline_{day:%Y%m%d}.json"


def purge_other_days(data_dir: Path, today: date) -> list[str]:
    data_dir.mkdir(parents=True, exist_ok=True)
    removed = []
    for p in data_dir.iterdir():
        m = _DAY_FILE.match(p.name)
        if m and m.group(2) != f"{today:%Y%m%d}":
            p.unlink(missing_ok=True)
            removed.append(p.name)
    return removed


def load_baseline(path: Path) -> DayBaseline | None:
    if not path.exists():
        return None
    try:
        return DayBaseline.from_json(json.loads(path.read_text(encoding="utf-8")))
    except (ValueError, KeyError, TypeError):
        return None


def save_baseline(path: Path, b: DayBaseline) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(b.to_json(), fh, indent=1)
    os.replace(tmp, path)


class History:
    """Append-only evaluation log for one day."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS evals ("
            " id INTEGER PRIMARY KEY, ts TEXT NOT NULL, decision TEXT, chosen TEXT,"
            " changed INTEGER NOT NULL DEFAULT 0, row TEXT NOT NULL)"
        )
        self._db.execute("CREATE INDEX IF NOT EXISTS evals_ts ON evals(ts)")
        self._db.commit()

    def append(self, row: dict[str, Any], *, changed: bool) -> None:
        self._db.execute(
            "INSERT INTO evals(ts, decision, chosen, changed, row) VALUES (?,?,?,?,?)",
            (row["ts"], row.get("decision"), row.get("chosen"), int(changed), json.dumps(row, default=str)),
        )
        self._db.commit()

    def close(self) -> None:
        self._db.close()


def read_history(path: Path) -> list[dict[str, Any]]:
    """Read-only access for the UI (a separate connection, WAL-safe)."""
    if not path.exists():
        return []
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT row, changed FROM evals ORDER BY id").fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()
    out = []
    for raw, changed in rows:
        d = json.loads(raw)
        d["verdict_changed"] = bool(changed)
        out.append(d)
    return out
