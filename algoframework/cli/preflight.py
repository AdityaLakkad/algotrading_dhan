"""`python -m algoframework.cli.preflight` -- the four layers, before anything runs.

PLAN.md Phase 5. Exits non-zero on any failure, so it can gate a systemd unit
or a cron wrapper.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from algoframework.core.clock import RealClock
from algoframework.core.config import load_config, resolve_armed
from algoframework.core.secrets import load_env_file, resolve_secret
from algoframework.data.scripmaster import ScripMaster
from algoframework.persistence.migrations_runner import connect
from algoframework.runtime.preflight import (
    Preflight,
    check_config_stamp,
    check_host_timezone,
    check_lot_size,
    check_market_calendar,
    check_migrations,
    check_not_armed_without_all_gates,
    check_token_survives_session,
)

ROOT = Path(__file__).resolve().parents[2]


def build_preflight(
    *,
    config_path: Path,
    db_path: Path,
    scripmaster_path: Path,
    underlying: str,
    expected_stamp: str | None,
    cli_armed: bool,
) -> Preflight:
    clock = RealClock()
    loaded = load_config(config_path)
    conn = connect(db_path)

    def token_info():  # type: ignore[no-untyped-def]
        from algoframework.data.sources.dhan_auth import decode_token

        env = load_env_file(ROOT / ".dhan_env", required=False)
        token = resolve_secret("DHAN_ACCESS_TOKEN", env_file=env)
        assert token is not None
        return decode_token(token)

    armed = resolve_armed(loaded.config, cli_armed=cli_armed)

    return (
        Preflight(clock=clock)
        .add(1, "host timezone is IST", check_host_timezone(clock))
        .add(
            1, "access token outlives the session", check_token_survives_session(token_info, clock)
        )
        .add(
            2,
            f"{underlying} lot size",
            check_lot_size(
                lambda: ScripMaster.from_csv(scripmaster_path).lot_size(underlying), underlying
            ),
        )
        .add(
            3,
            "trading calendar",
            check_market_calendar(clock.today(), tuple(loaded.config.session.holidays)),
        )
        .add(4, "database migrations", check_migrations(lambda: conn))
        .add(4, "config stamp", check_config_stamp(loaded.stamp, expected_stamp))
        .add(4, "arming gates", check_not_armed_without_all_gates(armed, places_real_orders=False))
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="preflight", description=__doc__.split("\n")[0])
    parser.add_argument("--config", type=Path, default=ROOT / "config/framework.yaml")
    parser.add_argument("--db", type=Path, default=ROOT / "state/algoframework.db")
    parser.add_argument(
        "--scripmaster",
        type=Path,
        default=ROOT / "tests/fixtures/scripmaster/dhan_scrip_master_nifty_20260826.csv",
    )
    parser.add_argument("--underlying", default="NIFTY")
    parser.add_argument("--expect-stamp", default=None)
    parser.add_argument("--armed", action="store_true", help="third arming gate (CLI)")
    args = parser.parse_args(argv)

    print("PREFLIGHT -- four layers, all must pass\n")
    try:
        preflight = build_preflight(
            config_path=args.config,
            db_path=args.db,
            scripmaster_path=args.scripmaster,
            underlying=args.underlying,
            expected_stamp=args.expect_stamp,
            cli_armed=args.armed,
        )
    except Exception as exc:
        print(f"could not build preflight: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    report = preflight.run()
    print(report.render())
    print()
    if report.passed:
        print("PREFLIGHT PASSED")
        return 0
    print(
        f"PREFLIGHT FAILED -- {len(report.failures)} of {len(report.results)} checks",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
