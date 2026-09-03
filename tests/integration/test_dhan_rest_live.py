"""Live REST probes. Marked integration; skipped without credentials.

Nothing here is a substitute for the fixture tests -- those pin exact values.
These answer a different question: is the payload we saved still the payload
Dhan sends? A schema change upstream is invisible to a fixture test by
construction.
"""

from __future__ import annotations

import time
from datetime import timedelta
from pathlib import Path

import pytest

from algoframework.core.clock import RealClock
from algoframework.core.errors import DataError
from algoframework.core.secrets import load_env_file, resolve_secret
from algoframework.data.normalize import CHAIN_FIELD_MAP
from algoframework.data.sources.dhan_rest import IDX_SEGMENT, DhanRestSource

pytestmark = pytest.mark.integration

ENV_PATH = Path(__file__).resolve().parents[2] / ".dhan_env"
NIFTY_SCRIP = 13


def wait_for_chain(source: DhanRestSource) -> None:
    """Block until the 3s chain throttle allows another call.

    This is the pattern a real poll loop uses: ask the throttle how long it has
    to wait and schedule around it, rather than expecting the library to block
    on its behalf. Doing it here also keeps these tests honest -- they are
    subject to the same rate limit as production, not exempt from it.
    """
    remaining = source.chain_throttle.time_until_ready().total_seconds()
    if remaining > 0:
        time.sleep(remaining + 0.05)


def skip_if_rate_limited(exc: DataError) -> None:
    """A 429 here means ANOTHER process used the account's window.

    Our throttle is per-process; the limit is per-account (FINDINGS.md F-089).
    Running `cli.dump chain` just before the suite is enough to trigger it. That
    is a real gap in the design, recorded as a finding -- but it is not this
    test's subject, and failing here would point at the wrong thing.
    """
    if exc.reason == "dhan_rate_limited":
        pytest.skip("account rate-limit window used by another process (F-089)")
    raise exc


@pytest.fixture(scope="module")
def source() -> DhanRestSource:
    if not ENV_PATH.exists():
        pytest.skip(".dhan_env not present")
    env = load_env_file(ENV_PATH, required=False)
    client = resolve_secret("DHAN_CLIENT_ID", env_file=env, required=False)
    token = resolve_secret("DHAN_ACCESS_TOKEN", env_file=env, required=False)
    if not client or not token:
        pytest.skip("credentials not set")
    src = DhanRestSource(client.reveal(), token.reveal(), clock=RealClock())
    try:
        src.expiries(NIFTY_SCRIP)
    except DataError as exc:
        pytest.skip(f"Dhan unavailable ({exc.reason}); run `python autologin.py check`")
    return src


def test_expiries_are_live_and_ordered(source: DhanRestSource) -> None:
    expiries = source.expiries(NIFTY_SCRIP)
    assert expiries and list(expiries) == sorted(expiries)
    assert expiries[0] >= RealClock().today() - timedelta(days=1)


def test_live_chain_still_has_every_field_we_map(source: DhanRestSource) -> None:
    """Catches an upstream schema change that a fixture test cannot see."""
    expiry = source.expiries(NIFTY_SCRIP)[0]
    wait_for_chain(source)
    try:
        chain = source.chain(NIFTY_SCRIP, expiry, underlying="NIFTY", segment=IDX_SEGMENT)
    except DataError as exc:
        skip_if_rate_limited(exc)
        raise
    assert chain.spot > 0
    assert len(chain.quotes) > 50

    q = next(iter(chain.quotes.values()))
    for attr in ("ltp", "oi", "oi_prev", "volume", "security_id"):
        assert hasattr(q, attr), f"{attr} missing -- CHAIN_FIELD_MAP is stale"
    assert set(CHAIN_FIELD_MAP) >= {"ltp", "oi", "oi_prev"}


def test_live_chain_carries_no_exchange_timestamp(source: DhanRestSource) -> None:
    """F-084, re-checked against today's payload rather than yesterday's."""
    expiry = source.expiries(NIFTY_SCRIP)[0]
    wait_for_chain(source)
    chain = source.chain(NIFTY_SCRIP, expiry, underlying="NIFTY")
    assert all(q.ts_exchange is None for q in chain.quotes.values())


def test_the_throttle_refuses_a_second_immediate_chain_call(
    source: DhanRestSource,
) -> None:
    """Against the REAL endpoint: the 3s cap is enforced by us, before the wire.

    Refusing rather than sleeping is deliberate -- a library that silently
    blocks its caller for three seconds is one that will eventually block the
    feed thread.
    """
    expiry = source.expiries(NIFTY_SCRIP)[0]
    wait_for_chain(source)
    source.chain(NIFTY_SCRIP, expiry, underlying="NIFTY")
    with pytest.raises(DataError, match="throttled"):
        source.chain(NIFTY_SCRIP, expiry, underlying="NIFTY")


def test_live_option_candles_are_fetchable(source: DhanRestSource) -> None:
    """FINDINGS.md F-086 -- closes the strategy spec's 'NOT verified'."""
    expiry = source.expiries(NIFTY_SCRIP)[0]
    wait_for_chain(source)
    chain = source.chain(NIFTY_SCRIP, expiry, underlying="NIFTY")
    atm = min(chain.quotes, key=lambda k: abs(k[0] - chain.spot))
    quote = chain.quotes[atm]

    today = RealClock().today()
    bars = source.candles(
        quote.security_id,
        segment="NSE_FNO",
        instrument="OPTIDX",
        interval="5",
        start=today - timedelta(days=4),
        end=today,
    )
    assert bars, "expected option candles for the ATM leg"
    assert all(b.ts_close > b.ts_open for b in bars)
