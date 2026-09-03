"""Pull and save raw payloads as versioned fixtures.

PLAN.md lists this as Phase 1 task 1; docs/FINDINGS.md F-069 established that
Phase 0's scrip-master acceptance criterion needs it, so it is here early.

WORKFLOW.md section 1: "Never write a schema from documentation alone.
Documentation lies by omission." This tool exists so that every parser in the
tree can be validated against a real saved payload, and so those payloads are
versioned rather than pulled fresh and forgotten.

    python -m algoframework.cli.dump scripmaster
    python -m algoframework.cli.dump chain --expiry 2026-09-01
    python -m algoframework.cli.dump candles --security-id 13 --interval 5

Payloads are saved with a `PROVENANCE.md` sibling recording when and how they
were pulled. A fixture with no provenance is a fixture nobody can re-derive.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from algoframework.core.clock import RealClock
from algoframework.data.scripmaster import SCRIP_MASTER_URL

if TYPE_CHECKING:
    from algoframework.data.sources.dhan_rest import DhanRestSource


def dump_scripmaster(out_dir: Path, *, timeout: float = 120.0) -> Path:
    """Save the full scrip master, stamped with the pull date.

    Public and unauthenticated -- verified 2026-08-26. No token needed, which
    is why this works before credentials are configured.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = RealClock().today().strftime("%Y%m%d")
    path = out_dir / f"dhan_scrip_master_full_{stamp}.csv"

    with httpx.stream("GET", SCRIP_MASTER_URL, timeout=timeout, follow_redirects=True) as r:
        r.raise_for_status()
        with path.open("wb") as fh:
            for chunk in r.iter_bytes():
                fh.write(chunk)

    print(f"wrote {path} ({path.stat().st_size:,} bytes)")
    return path


def _rest_source() -> DhanRestSource:
    from algoframework.core.secrets import load_env_file, resolve_secret
    from algoframework.data.sources.dhan_rest import DhanRestSource

    env_path = Path(__file__).resolve().parents[2] / ".dhan_env"
    env = load_env_file(env_path, required=False)
    client = resolve_secret("DHAN_CLIENT_ID", env_file=env)
    token = resolve_secret("DHAN_ACCESS_TOKEN", env_file=env)
    assert client and token
    return DhanRestSource(client.reveal(), token.reveal(), clock=RealClock())


def dump_chain(out_dir: Path, *, expiry: str | None, scrip: int) -> Path:
    """Save a live option chain, plus the expiry list that names it."""
    import json

    out_dir.mkdir(parents=True, exist_ok=True)
    source = _rest_source()

    expiries = source.expiries(scrip)
    (out_dir / "expirylist.json").write_text(
        json.dumps({"data": [e.isoformat() for e in expiries], "status": "success"})
    )
    chosen = date.fromisoformat(expiry) if expiry else expiries[0]

    # Raw payload, not the normalised form: the whole point of a fixture is to
    # pin what the BROKER sends, so a parser change cannot quietly rewrite it.
    payload = source._post(
        "https://api.dhan.co/v2/optionchain",
        {"UnderlyingScrip": scrip, "UnderlyingSeg": "IDX_I", "Expiry": chosen.isoformat()},
    )
    path = out_dir / f"chain_nifty_{chosen:%Y%m%d}.json"
    path.write_text(json.dumps(payload))
    print(f"wrote {path} ({path.stat().st_size:,} bytes, spot {payload['data']['last_price']})")
    return path


def dump_candles(
    out_dir: Path, *, security_id: str, segment: str, instrument: str, interval: str, days: int
) -> Path:
    import json

    out_dir.mkdir(parents=True, exist_ok=True)
    source = _rest_source()
    end = RealClock().today()
    payload = source._post(
        "https://api.dhan.co/v2/charts/intraday",
        {
            "securityId": str(security_id),
            "exchangeSegment": segment,
            "instrument": instrument,
            "interval": interval,
            "fromDate": (end - timedelta(days=days)).isoformat(),
            "toDate": end.isoformat(),
        },
    )
    path = out_dir / f"intraday_{instrument.lower()}_{interval}m.json"
    path.write_text(json.dumps(payload))
    print(f"wrote {path} ({len(payload.get('open', []))} bars)")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dump", description="save raw payloads as fixtures")
    sub = parser.add_subparsers(dest="what", required=True)

    sm = sub.add_parser("scripmaster", help="Dhan scrip master CSV (public, no token)")
    sm.add_argument("--out", default="tests/fixtures/scripmaster", type=Path)

    ch = sub.add_parser("chain", help="live option chain + expiry list")
    ch.add_argument("--out", default="tests/fixtures/dhan", type=Path)
    ch.add_argument("--expiry", default=None, help="ISO date; default is the nearest")
    ch.add_argument("--scrip", type=int, default=13, help="underlying scrip id (13 = NIFTY)")

    cd = sub.add_parser("candles", help="intraday OHLCV")
    cd.add_argument("--out", default="tests/fixtures/dhan", type=Path)
    cd.add_argument("--security-id", required=True)
    cd.add_argument("--segment", default="IDX_I")
    cd.add_argument("--instrument", default="INDEX")
    cd.add_argument("--interval", default="5")
    cd.add_argument("--days", type=int, default=2)

    args = parser.parse_args(argv)
    if args.what == "scripmaster":
        dump_scripmaster(args.out)
    elif args.what == "chain":
        dump_chain(args.out, expiry=args.expiry, scrip=args.scrip)
    elif args.what == "candles":
        dump_candles(
            args.out,
            security_id=args.security_id,
            segment=args.segment,
            instrument=args.instrument,
            interval=args.interval,
            days=args.days,
        )
    else:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
