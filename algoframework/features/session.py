"""Session baselines, captured once and persisted to disk.

PLAN.md Phase 2 task 6. the strategy spec.

**Persistence is not an optimisation.** The three scheduled scans (09:16 /
10:15 / 12:15, section 30.3) are separate processes. Without a file on disk the
10:15 process would capture its own baseline from its own first read, making
`iv_now == iv_base` and D1 read ~0 all day. Section 4 says exactly this.

Captured once per day per index, then LOCKED. A baseline that moves is not a
baseline -- D1 measures change *against 09:15*, and re-capturing it mid-session
would silently reset that to zero.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass
from datetime import date, datetime, time
from pathlib import Path

from algoframework.core.clock import IST, Clock
from algoframework.core.errors import DataError

#: the strategy spec: `base_late` is set when capture happens after 09:30.
BASE_LATE_AFTER = time(9, 30)
STATE_DIR = Path("state")


@dataclass(frozen=True, slots=True)
class SessionBaselines:
    """The values frozen at session start. the strategy spec.

    Every field is Optional and means what it says: `None` is "not captured",
    never zero. A missing `iv_base_ce` must reach D1 as a refusal, not as a
    0.0 that scores 3 (F-021).
    """

    trade_date: date
    underlying: str
    captured_at: datetime
    #: Per side -- D1 scores each side against its OWN baseline (section 7).
    iv_base_ce: float | None = None
    iv_base_pe: float | None = None
    vix_base: float | None = None
    vix_prev: float | None = None
    hv30: float | None = None
    y_high: float | None = None
    y_low: float | None = None
    y_close: float | None = None
    #: A | B | C, classified once and LOCKED (section 4, section 5).
    regime: str | None = None
    #: True when captured after 09:30. the strategy spec calls this an
    #: "interpretation warning" with no mechanical effect; F-054 questions
    #: whether it should also force non-live-eligible. Recorded, not acted on.
    base_late: bool = False
    config_stamp: str | None = None

    def to_json(self) -> str:
        payload = asdict(self)
        payload["trade_date"] = self.trade_date.isoformat()
        payload["captured_at"] = self.captured_at.isoformat()
        return json.dumps(payload, indent=2, sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> SessionBaselines:
        raw = json.loads(text)
        raw["trade_date"] = date.fromisoformat(raw["trade_date"])
        raw["captured_at"] = datetime.fromisoformat(raw["captured_at"])
        return cls(**raw)


def baseline_path(trade_date: date, *, state_dir: Path = STATE_DIR) -> Path:
    """`state/session_YYYYMMDD.json`, per the strategy spec."""
    return state_dir / f"session_{trade_date:%Y%m%d}.json"


def is_late(captured_at: datetime) -> bool:
    return captured_at.astimezone(IST).time() > BASE_LATE_AFTER


def save(baselines: SessionBaselines, *, state_dir: Path = STATE_DIR) -> Path:
    """Write atomically. A half-written baseline file is worse than none.

    Same reasoning as the token file: `os.replace` within one directory is
    atomic, so a crash mid-write leaves the previous file intact rather than a
    truncated JSON that would fail to parse at 09:16 the next morning.
    """
    state_dir.mkdir(parents=True, exist_ok=True)
    path = baseline_path(baselines.trade_date, state_dir=state_dir)
    fd, tmp = tempfile.mkstemp(dir=str(state_dir), prefix=".session_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(baselines.to_json())
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


def load(trade_date: date, *, state_dir: Path = STATE_DIR) -> SessionBaselines | None:
    """Read today's baselines, or None if they were never captured."""
    path = baseline_path(trade_date, state_dir=state_dir)
    if not path.exists():
        return None
    try:
        return SessionBaselines.from_json(path.read_text(encoding="utf-8"))
    except (ValueError, TypeError, KeyError) as exc:
        raise DataError(
            f"{path} is not a readable baseline file: {exc}", reason="baseline_corrupt"
        ) from exc


def capture_once(
    candidate: SessionBaselines, *, clock: Clock, state_dir: Path = STATE_DIR
) -> SessionBaselines:
    """Return today's baselines, capturing them only if they do not exist.

    **Idempotent by design.** Section 4 says baselines are captured once and
    locked; this is the function that enforces it, so a second scheduled process
    at 10:15 reads the 09:16 file rather than overwriting it with its own first
    read. Overwriting would make `iv_now == iv_base` and zero D1 for the day.

    `base_late` is stamped from the clock at capture time, not passed in, so it
    cannot be set to a convenient value by the caller.
    """
    existing = load(candidate.trade_date, state_dir=state_dir)
    if existing is not None:
        return existing

    stamped = SessionBaselines(
        **{
            **asdict(candidate),
            "trade_date": candidate.trade_date,
            "captured_at": clock.now(),
            "base_late": is_late(clock.now()),
        }
    )
    save(stamped, state_dir=state_dir)
    return stamped
