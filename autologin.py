#!/usr/bin/env python3
"""Dhan token lifecycle: check, renew, cold login, and the daily cron entrypoint.

    python autologin.py check     # status; mutates nothing
    python autologin.py ensure    # THE CRON ENTRYPOINT -- renew iff needed
    python autologin.py renew     # force a rotation now
    python autologin.py login     # cold login via PIN + TOTP (no token needed)
    python autologin.py install-cron

WHAT IS ACTUALLY AUTOMATABLE (verified against dhanhq.co/docs/v2/authentication
on 2026-08-27, for a SELF / non-partner account):

    RenewToken   unattended, but needs a LIVE token. Miss the window and it is
                 closed to you.
    TOTP login   unattended from cold. Needs TOTP enabled and PIN + TOTP secret
                 on disk. This is the only path that recovers a DEAD token
                 without a human.

So `ensure` uses renewal as the routine path and TOTP as the recovery path. A
rotator with renewal alone is one missed cron run away from needing a person,
and the person is asleep at 08:40.

THE TOKEN IS NEVER PRINTED. Not by this tool, not on error, not in --json.
Every value is wrapped in core.secrets.Secret, whose __str__ is "<redacted>".
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from algoframework.core.clock import RealClock  # noqa: E402
from algoframework.core.errors import AlgoFrameworkError  # noqa: E402
from algoframework.core.secrets import Secret, load_env_file, resolve_secret  # noqa: E402
from algoframework.data.sources.dhan_auth import (  # noqa: E402
    DhanAuthError,
    DhanCredentials,
    TokenTooShortError,
    assert_token_survives_session,
    decode_token,
    fetch_profile,
    login_with_totp,
    renew_token,
    session_end_today,
)

ENV_PATH = ROOT / ".dhan_env"
TOKEN_KEY = "DHAN_ACCESS_TOKEN"
CLIENT_KEY = "DHAN_CLIENT_ID"
PIN_KEY = "DHAN_PIN"
TOTP_KEY = "DHAN_TOTP_SECRET"


# ---------------------------------------------------------------------------
# Loading and atomic persistence
# ---------------------------------------------------------------------------


def load_credentials(*, require_token: bool = True) -> DhanCredentials:
    env = load_env_file(ENV_PATH, required=False)
    client_id = resolve_secret(CLIENT_KEY, env_file=env)
    token = resolve_secret(TOKEN_KEY, env_file=env, required=require_token)
    return DhanCredentials(
        client_id=client_id.reveal() if client_id else "",
        access_token=token or Secret(""),
        pin=resolve_secret(PIN_KEY, env_file=env, required=False),
        totp_secret=resolve_secret(TOTP_KEY, env_file=env, required=False),
    )


def write_token(new_token: Secret) -> None:
    """Replace the token line in .dhan_env, atomically, mode 600.

    Atomic because the alternative is a truncated credentials file after a
    crash, which locks you out just as effectively as a wrong token. Written to
    a temp file in the SAME directory (so os.replace stays on one filesystem
    and is therefore genuinely atomic), fsynced, then renamed over the original.

    No .bak is kept: RenewToken has already expired the old token, so a backup
    would be a second copy of a useless credential lying around. Correctness
    comes from validating the new token BEFORE this is called, not from being
    able to roll back to a dead one.
    """
    existing = ENV_PATH.read_text(encoding="utf-8") if ENV_PATH.exists() else ""
    lines = existing.splitlines()

    replaced = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        key = stripped.removeprefix("export ").split("=", 1)[0].strip()
        if key == TOKEN_KEY:
            prefix = "export " if stripped.startswith("export ") else ""
            lines[i] = f"{prefix}{TOKEN_KEY}={new_token.reveal()}"
            replaced = True
            break
    if not replaced:
        lines.append(f"{TOKEN_KEY}={new_token.reveal()}")

    fd, tmp_name = tempfile.mkstemp(dir=str(ENV_PATH.parent), prefix=".dhan_env.", suffix=".tmp")
    try:
        os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)  # 600 before any content lands
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, ENV_PATH)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def validate_new_token(client_id: str, token: Secret) -> DhanCredentials:
    """Prove a token works BEFORE persisting it.

    Decoding catches a malformed response; the live probe catches a token the
    server will not actually accept. Persisting first and checking later is how
    you end up with a credentials file that looks fine and is not.
    """
    info = decode_token(token)
    creds = DhanCredentials(client_id=client_id or info.client_id, access_token=token)
    fetch_profile(creds)
    return creds


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def describe(creds: DhanCredentials, *, probe: bool = True) -> dict[str, object]:
    clock = RealClock()
    now = clock.now()
    info = decode_token(creds.access_token)
    cutoff = session_end_today(clock) + timedelta(minutes=30)

    report: dict[str, object] = {
        "client_id": info.client_id,
        "token_fingerprint": creds.access_token.fingerprint(),
        "consumer_type": info.consumer_type,
        "issued_at": info.issued_at.isoformat(),
        "expires_at": info.expires_at.isoformat(),
        "hours_remaining": round(info.seconds_remaining(now) / 3600, 2),
        "expired": info.is_expired(now),
        "survives_today_session": not info.expires_before(cutoff),
        "cold_login_available": creds.can_cold_login,
    }

    if probe and not info.is_expired(now):
        profile = fetch_profile(creds)
        report["probe"] = "ok"
        report["token_validity_server"] = profile.token_validity
        report["active_segment"] = profile.active_segment
        report["data_plan"] = profile.data_plan
        report["data_validity"] = profile.data_validity
    return report


def print_human(report: dict[str, object]) -> None:
    ok = "OK" if report.get("probe") == "ok" else "--"
    print(f"  client id           {report['client_id']}")
    print(f"  token fingerprint   {report['token_fingerprint']}  (not the token)")
    print(f"  consumer type       {report['consumer_type']}")
    print(f"  issued              {report['issued_at']}")
    print(f"  expires             {report['expires_at']}")
    print(f"  remaining           {report['hours_remaining']} h")
    print(f"  live probe          {ok}")
    if "active_segment" in report:
        print(f"  segments            {report['active_segment']}")
        print(f"  data plan           {report['data_plan']} (until {report['data_validity']})")
    survives = report["survives_today_session"]
    print(f"  survives session    {'yes' if survives else 'NO -- expires mid-session'}")
    print(
        f"  cold login (TOTP)   {'configured' if report['cold_login_available'] else 'not configured'}"
    )


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_check(args: argparse.Namespace) -> int:
    creds = load_credentials()
    report = describe(creds, probe=not args.offline)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print("Dhan token status")
        print_human(report)

    if report["expired"]:
        print("\nTOKEN IS EXPIRED.", file=sys.stderr)
        return 2
    if not report["survives_today_session"]:
        print(
            "\nToken expires before today's session ends. Run: python autologin.py renew",
            file=sys.stderr,
        )
        return 3
    return 0


def _rotate(creds: DhanCredentials, *, via: str) -> DhanCredentials:
    """Obtain a new token and persist it.

    PERSIST FIRST, VALIDATE SECOND. That ordering looks wrong and is not.

    Both rotation calls SPEND the old credential: the moment RenewToken returns,
    the previous token is dead. So from that instant the only copy of a usable
    credential is the response in memory, and anything that can raise before it
    reaches disk -- a transient network blip during the validation probe, a
    timeout, a 500 -- destroys it and locks the account out. Validating first
    trades a certain loss for an uncertain one.

    Writing first means the worst case is a token on disk that turns out to be
    unusable, which is recoverable by inspection and by `autologin.py set`.
    Losing it is not recoverable at all without TOTP cold login, which is
    deferred (PLAN.md D1).

    The validation still runs, immediately after, and still raises loudly -- it
    just cannot take the token with it. See docs/FINDINGS.md F-082 for the
    incident that motivated this.
    """
    if via == "renew":
        new = renew_token(creds)
    else:
        if not creds.can_cold_login:
            raise DhanAuthError(
                f"cold login needs {PIN_KEY} and {TOTP_KEY} in .dhan_env",
                reason="dhan_cold_login_unconfigured",
            )
        assert creds.pin is not None and creds.totp_secret is not None
        new = login_with_totp(creds.client_id, creds.pin, creds.totp_secret)

    write_token(new)
    return validate_new_token(creds.client_id, new)


def cmd_renew(args: argparse.Namespace) -> int:
    creds = load_credentials()
    print("Renewing. This expires the current token immediately.")
    rotated = _rotate(creds, via="renew")
    print("Renewed and written to .dhan_env (mode 600).")
    print_human(describe(rotated))
    return 0


def cmd_login(args: argparse.Namespace) -> int:
    creds = load_credentials(require_token=False)
    rotated = _rotate(creds, via="totp")
    print("Cold login succeeded; token written to .dhan_env (mode 600).")
    print_human(describe(rotated))
    return 0


def cmd_ensure(args: argparse.Namespace) -> int:
    """The cron entrypoint: keep a token that outlives today's session, with slack.

    Two independent renewal triggers, because one is not enough:

    (a) **Session guard** -- the token would die before 15:30 + margin. This is
        the operational requirement.

    (b) **Slack guard** -- fewer than ``--min-hours`` left. This exists because
        a 24h token on a once-daily schedule converges on renewing at the exact
        instant it expires: renew at 08:40 and the new expiry is 08:40 tomorrow,
        which is precisely when the next run fires. Remaining hits 0.0 and stays
        there, so a second of cron lag, a busy host or a slow DNS lookup leaves
        a dead token -- and a dead token cannot be renewed at all.

    The fix is to rotate strictly more often than the token's lifetime. Run
    twice a day, 12h apart, with ``--min-hours 16``: every run renews, and the
    margin never drops below ~12h. Renewing "unnecessarily" costs one HTTP call;
    the alternative costs a manual regeneration before the open.
    """
    creds = load_credentials(require_token=False)
    clock = RealClock()

    if not creds.access_token:
        print("No token present.")
        return _recover(creds)

    info = decode_token(creds.access_token)
    remaining_h = info.seconds_remaining(clock.now()) / 3600

    if info.is_expired(clock.now()):
        print("Token is expired; renewal is no longer possible.")
        return _recover(creds)

    reason = ""
    try:
        assert_token_survives_session(info, clock=clock)
    except TokenTooShortError as exc:
        reason = exc.message.splitlines()[0]
    if not reason and remaining_h < args.min_hours:
        reason = f"only {remaining_h:.1f} h left (< --min-hours {args.min_hours})"

    if not reason:
        print(f"Token good for {remaining_h:.1f} h; survives today's session. No action.")
        return 0

    print(f"Renewing: {reason}")
    rotated = _rotate(creds, via="renew")
    new_info = decode_token(rotated.access_token)
    print(f"Renewed. New expiry {new_info.expires_at.isoformat()}.")
    return 0


def _recover(creds: DhanCredentials) -> int:
    """Last resort when renewal is impossible: TOTP cold login, or a human."""
    if not creds.can_cold_login:
        print(
            f"Cannot recover unattended: set {PIN_KEY} and {TOTP_KEY} in .dhan_env "
            "(PLAN.md DEFERRED BY DECISION, D1), or run `autologin.py set` with a "
            "token generated at web.dhan.co.",
            file=sys.stderr,
        )
        return 2
    _rotate(creds, via="totp")
    print("Recovered via TOTP cold login.")
    return 0


def cmd_set(args: argparse.Namespace) -> int:
    """Install a token generated by hand at web.dhan.co.

    Reads from a hidden prompt or a pipe -- never from argv, because a token
    passed as an argument lands in shell history, in `ps` output, and in any
    process listing on the box.

    This is the recovery path when renewal is impossible: the token has expired,
    or a rotation returned something unparseable. See docs/FINDINGS.md F-082.
    """
    if not sys.stdin.isatty():
        token_text = sys.stdin.read().strip()
    else:
        import getpass

        print("Paste the access token from web.dhan.co -> My Profile -> Access DhanHQ APIs.")
        print("Input is hidden and is not echoed.")
        token_text = getpass.getpass("token: ").strip()

    if not token_text:
        print("No token supplied.", file=sys.stderr)
        return 2

    creds = load_credentials(require_token=False)
    write_token(Secret(token_text))
    validated = validate_new_token(creds.client_id, Secret(token_text))
    print("Token validated and written to .dhan_env (mode 600).")
    print_human(describe(validated))
    return 0


def cmd_install_cron(args: argparse.Namespace) -> int:
    py = ROOT / ".venv" / "bin" / "python"
    log = ROOT / "state" / "autologin.log"
    cmd = f"cd {ROOT} && {py} autologin.py ensure --min-hours {args.min_hours} >> {log} 2>&1"

    print("Rotate TWICE a day, 12 h apart. A 24 h token on a once-daily schedule")
    print("converges on renewing at the exact instant it expires -- and a dead token")
    print("cannot be renewed. Two runs keep the margin at ~12 h at all times.\n")
    print("The 08:40 slot is 35 min before the 09:15 open, so a failure surfaces")
    print("while there is still time to act.\n")
    print("crontab -e, then add:\n")
    print(f"  40 8 * * 1-5 {cmd}")
    print(f"  40 20 * * 1-5 {cmd}\n")
    print("Then verify the host timezone is IST:\n")
    print("  date +%Z%z      # expect IST+0530\n")
    print("cron uses the HOST timezone, not the app's. On a UTC host these would fire")
    print("at 14:10 and 02:10 IST -- the first lands mid-session, the second on the")
    print("wrong day. PLAN.md Phase 5 drills 'host clock set to UTC' for this reason.")
    return 0


LAUNCHD_LABEL = "com.algoframework.autologin"


def _launchd_plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"


def cmd_install_launchd(args: argparse.Namespace) -> int:
    """Install rotation as a launchd agent instead of a cron job.

    **On macOS, cron silently skips jobs while the machine is asleep and does
    not run them on wake.** A laptop that sleeps through 08:40 simply loses that
    rotation, with no error anywhere -- which is exactly how a live token was
    lost between 2026-08-27 and 08-31 (docs/FINDINGS.md F-096).

    `launchd` with StartCalendarInterval runs a missed job when the machine
    wakes. That is the whole reason to prefer it here, and it is the difference
    between "the laptop was closed" being survivable and being a dead token.

    Note this does NOT make a laptop a suitable host for live trading -- the
    Mumbai VPS is what PLAN.md Phase 5 requires, and a machine that is always on
    makes the whole question moot. This is for the disarmed development phase.
    """
    py = ROOT / ".venv" / "bin" / "python"
    log = ROOT / "state" / "autologin.log"
    plist_path = _launchd_plist_path()

    hours = "".join(
        f"        <dict><key>Hour</key><integer>{h}</integer>"
        f"<key>Minute</key><integer>40</integer></dict>\n"
        for h in (8, 20)
    )
    plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>{LAUNCHD_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>{py}</string>
        <string>{ROOT / "autologin.py"}</string>
        <string>ensure</string>
        <string>--min-hours</string>
        <string>{args.min_hours}</string>
    </array>
    <key>WorkingDirectory</key><string>{ROOT}</string>
    <key>StandardOutPath</key><string>{log}</string>
    <key>StandardErrorPath</key><string>{log}</string>
    <!-- Unlike cron, a job missed while asleep RUNS ON WAKE. -->
    <key>StartCalendarInterval</key>
    <array>
{hours}    </array>
    <key>RunAtLoad</key><false/>
</dict>
</plist>
"""
    if args.write:
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        plist_path.write_text(plist)
        print(f"Wrote {plist_path}\n")
        print("Now load it, and remove the cron entries so they do not both rotate:\n")
        print(f"  launchctl unload {plist_path} 2>/dev/null")
        print(f"  launchctl load {plist_path}")
        print("  crontab -e        # delete the two autologin lines\n")
        print(f"  launchctl list | grep {LAUNCHD_LABEL}")
        return 0

    print("macOS cron does NOT run jobs missed while the machine was asleep.")
    print("launchd's StartCalendarInterval DOES run them on wake. See FINDINGS.md F-096.\n")
    print("Write the agent with:\n\n  python autologin.py install-launchd --write\n")
    print("Plist that would be written:\n")
    print(plist)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="autologin", description=__doc__.split("\n")[0])
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--offline", action="store_true", help="skip the live probe")
    sub = parser.add_subparsers(dest="cmd", required=True)

    for name, fn, help_text in (
        ("check", cmd_check, "report token status; mutates nothing"),
        ("ensure", cmd_ensure, "renew only if the token will not survive today's session"),
        ("renew", cmd_renew, "force a rotation now (expires the current token)"),
        ("login", cmd_login, "cold login via PIN + TOTP"),
        ("set", cmd_set, "install a hand-generated token (hidden prompt or pipe)"),
        ("install-cron", cmd_install_cron, "print crontab lines (NOT wake-safe on macOS)"),
        ("install-launchd", cmd_install_launchd, "macOS launchd agent; runs missed jobs on wake"),
    ):
        p = sub.add_parser(name, help=help_text)
        # Repeat the shared flags per subcommand so both `--json check` and
        # `check --json` work; argparse does not inherit them otherwise.
        p.add_argument("--json", action="store_true", help="machine-readable output")
        p.add_argument("--offline", action="store_true", help="skip the live probe")
        p.add_argument("--write", action="store_true", help="write the file, do not just print")
        p.add_argument(
            "--min-hours",
            type=float,
            default=16.0,
            help="renew when fewer than this many hours remain (default 16; "
            "must exceed the interval between scheduled runs)",
        )
        p.set_defaults(func=fn)

    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except AlgoFrameworkError as exc:
        print(f"\n{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
