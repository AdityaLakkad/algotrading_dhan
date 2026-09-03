"""The rotation schedule must not converge on its own expiry.

A 24h token renewed once a day at a fixed time expires at exactly the moment
the next run fires. Remaining hits 0.0 and stays there, and a dead token cannot
be renewed at all -- the failure is unrecoverable without TOTP cold login,
which is deferred (PLAN.md D1).

These tests pin the property that makes the schedule safe: rotate strictly more
often than the token lives, and renew on slack rather than only on need.
See docs/FINDINGS.md F-083.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from algoframework.core.clock import ist_at

TOKEN_LIFETIME = timedelta(hours=24)
SESSION_CUTOFF_HOUR = 16  # 15:30 engine stop + 30 min margin


def _survives_session(expiry: datetime, now: datetime) -> bool:
    cutoff = now.replace(hour=SESSION_CUTOFF_HOUR, minute=0, second=0, microsecond=0)
    return now > cutoff or expiry >= cutoff


def simulate(slots: list[tuple[int, int]], *, min_hours: float, days: int = 10) -> float:
    """Run the schedule and return the worst margin seen at any scheduled run.

    A negative or zero result means the rotator locked itself out.
    """
    expiry = ist_at(2026, 8, 28, 8, 40) + TOKEN_LIFETIME
    worst = float("inf")
    for day in range(28, 28 + days):
        for hour, minute in slots:
            run = (
                ist_at(2026, 8, day, hour, minute)
                if day <= 31
                else ist_at(2026, 9, day - 31, hour, minute)
            )
            remaining = (expiry - run).total_seconds() / 3600
            worst = min(worst, remaining)
            if remaining <= 0:
                return worst  # dead: renewal is impossible from here
            if remaining < min_hours or not _survives_session(expiry, run):
                expiry = run + TOKEN_LIFETIME
    return worst


def test_once_daily_rotation_locks_itself_out() -> None:
    """The bug. Kept as a test so nobody 'simplifies' the cron back to one line."""
    assert simulate([(8, 40)], min_hours=16.0) <= 0


def test_twice_daily_rotation_keeps_a_margin() -> None:
    """The fix: rotate every 12h, renew below 16h. Margin never drops near zero."""
    assert simulate([(8, 40), (20, 40)], min_hours=16.0) >= 8.0


def test_min_hours_must_exceed_the_run_interval() -> None:
    """A threshold below the gap between runs means a run can decline to renew
    and leave the token to die before the next one."""
    # 12h apart, threshold 6h: a run sees 12h left, declines, next run sees 0.
    assert simulate([(8, 40), (20, 40)], min_hours=6.0) <= 0


@pytest.mark.parametrize("slots", [[(8, 40), (20, 40)], [(8, 40), (14, 40), (20, 40)]])
def test_safe_schedules_stay_safe_over_ten_days(slots: list[tuple[int, int]]) -> None:
    assert simulate(slots, min_hours=16.0, days=10) > 0


def test_the_shipped_cron_line_matches_the_tested_schedule() -> None:
    """install-cron must emit the schedule these tests prove, not a different one."""
    import importlib.util
    import io
    import sys
    from contextlib import redirect_stdout
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location("autologin_cron", root / "autologin.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["autologin_cron"] = module
    spec.loader.exec_module(module)

    buf = io.StringIO()
    with redirect_stdout(buf):
        module.cmd_install_cron(module.argparse.Namespace(min_hours=16.0))
    out = buf.getvalue()

    assert "40 8 * * 1-5" in out
    assert "40 20 * * 1-5" in out  # two runs, not one
    assert "--min-hours 16.0" in out  # threshold exceeds the 12h interval
    assert "IST" in out  # host-timezone warning is present
