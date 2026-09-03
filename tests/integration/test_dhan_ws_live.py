"""Live WebSocket feed. Marked integration; skipped without credentials.

These answer what no fixture can: is the wire format we decode still the wire
format Dhan sends, and are its timestamps still in the convention we corrected
for? A schema or convention change upstream is invisible to an offline test by
construction -- and F-092 showed the convention is not what the documentation
says.
"""

from __future__ import annotations

import time
from collections import Counter
from datetime import timedelta
from pathlib import Path

import pytest

from algoframework.core.clock import RealClock
from algoframework.core.errors import DataError
from algoframework.core.secrets import load_env_file, resolve_secret
from algoframework.data.sources.dhan_rest import DhanRestSource
from algoframework.data.sources.dhan_ws import (
    DhanFeed,
    instruments_for_chain,
    make_connect_factory,
)
from algoframework.data.sources.dhan_ws_protocol import REQUEST_SUBSCRIBE_FULL, FeedCode

pytestmark = pytest.mark.integration

ENV_PATH = Path(__file__).resolve().parents[2] / ".dhan_env"
OBSERVE_SECONDS = 15


@pytest.fixture(scope="module")
def creds() -> tuple[str, str]:
    if not ENV_PATH.exists():
        pytest.skip(".dhan_env not present")
    env = load_env_file(ENV_PATH, required=False)
    client = resolve_secret("DHAN_CLIENT_ID", env_file=env, required=False)
    token = resolve_secret("DHAN_ACCESS_TOKEN", env_file=env, required=False)
    if not client or not token:
        pytest.skip("credentials not set")
    return client.reveal(), token.reveal()


def _chain_with_backoff(rest: DhanRestSource, expiry, attempts: int = 3):  # type: ignore[no-untyped-def]
    """Fetch the chain, waiting out an ACCOUNT-level rate limit.

    docs/FINDINGS.md F-089: our throttle is per-process but Dhan's 1-req/3s cap
    is per-account. This module builds its own DhanRestSource, so its throttle
    starts empty and knows nothing about the call `test_dhan_rest_live.py` made
    a second earlier -- and the request is rejected upstream.

    Skipping on a 429 here would make the whole module vanish from a full-suite
    run while the phase gate still reported green, because pytest counts a skip
    as a pass. So this waits out the window instead. It is a bounded retry of an
    idempotent READ (GUARDRAILS.md section 2 rule 12 forbids unbounded retries,
    and rule 5 forbids blind resubmission of an ORDER -- neither applies to a
    rate-limited GET).

    The real fix is the shared filesystem-backed throttle F-089 proposes; this
    keeps the gate honest until that exists.
    """
    last: DataError | None = None
    for attempt in range(attempts):
        try:
            return rest.chain(13, expiry, underlying="NIFTY")
        except DataError as exc:
            if exc.reason not in ("dhan_rate_limited", "chain_throttled"):
                raise
            last = exc
            time.sleep(3.2 * (attempt + 1))
    assert last is not None
    raise last


@pytest.fixture(scope="module")
def atm_legs(creds: tuple[str, str]) -> tuple[str, ...]:
    client, token = creds
    rest = DhanRestSource(client, token, clock=RealClock())
    try:
        expiry = rest.expiries(13)[0]
        chain = _chain_with_backoff(rest, expiry)
    except DataError as exc:
        pytest.skip(f"chain unavailable ({exc.reason})")
    atm = min(chain.quotes, key=lambda k: abs(k[0] - chain.spot))
    legs = [
        chain.quotes[(atm[0] + i * 50.0, t)].security_id
        for i in (-1, 0, 1)
        for t in ("CE", "PE")
        if (atm[0] + i * 50.0, t) in chain.quotes
    ]
    return tuple(legs)


@pytest.fixture(scope="module")
def observed(creds: tuple[str, str], atm_legs: tuple[str, ...]):  # type: ignore[no-untyped-def]
    """Watch the live feed once; every test below reads the same sample."""
    client, token = creds
    feed = DhanFeed(
        # Short recv timeout + few reconnects: when the market is closed the
        # socket opens but never sends, and this must give up in seconds rather
        # than block the suite. A real session uses the defaults.
        make_connect_factory(token, client, recv_timeout=8.0),
        client_id=client,
        clock=RealClock(),
        instruments=instruments_for_chain(atm_legs),
        request_code=REQUEST_SUBSCRIBE_FULL,
        max_reconnects=2,
    )
    ticks = []
    # monotonic, not time(): this is an elapsed-duration measurement, and a
    # clock adjustment mid-observation must not end it early or never.
    start = time.monotonic()
    try:
        for tick in feed.ticks(sleep=time.sleep):
            ticks.append(tick)
            if time.monotonic() - start > OBSERVE_SECONDS:
                break
    except DataError as exc:
        # A silent feed exhausts the (small) reconnect budget rather than
        # hanging. F-108: recv() is now bounded by RECV_TIMEOUT.
        if not ticks:
            pytest.skip(f"feed delivered nothing ({exc.reason}); market closed?")
    finally:
        feed.close()
    if not ticks:
        pytest.skip("no ticks received (market closed, or the feed is silent)")
    return ticks, feed


def test_live_feed_decodes_without_errors(observed) -> None:  # type: ignore[no-untyped-def]
    """PLAN.md Phase 1 acceptance: zero decode errors."""
    ticks, feed = observed
    assert len(ticks) > 5
    assert feed.stats.decode_errors == 0
    assert feed.stats.packets_decoded == len(ticks)


def test_every_subscribed_instrument_is_quoted(observed, atm_legs: tuple[str, ...]) -> None:  # type: ignore[no-untyped-def]
    """A partial subscription is the silent failure resubscribe guards against."""
    ticks, _ = observed
    seen = {t.security_id for t in ticks}
    assert seen <= set(atm_legs)
    assert len(seen) >= min(2, len(atm_legs))


def test_live_timestamps_are_not_in_the_future(observed) -> None:  # type: ignore[no-untyped-def]
    """FINDINGS.md F-092, checked against the live feed rather than a fixture.

    The feed's "EPOCH" is IST wall-clock seconds, already +05:30. Decoded
    naively every timestamp lands 5.5 hours ahead -- and nothing raises: the
    staleness gate computes a negative age and passes everything forever.
    """
    ticks, _ = observed
    now = RealClock().now()
    stamped = [t.last_trade_time for t in ticks if t.last_trade_time is not None]
    assert stamped, "expected at least one traded leg"
    newest = max(stamped)
    assert newest <= now + timedelta(seconds=5), (
        f"feed timestamp {newest.isoformat()} is ahead of now {now.isoformat()}; "
        "the epoch convention has changed"
    )
    # ...and within the trading day, not merely 'not in the future'.
    assert now - newest < timedelta(hours=8)


def test_full_packets_carry_a_sane_five_level_book(observed) -> None:  # type: ignore[no-untyped-def]
    ticks, _ = observed
    fulls = [t for t in ticks if t.code is FeedCode.FULL and t.depth]
    if not fulls:
        pytest.skip("no FULL packets in this sample")
    tick = fulls[0]
    assert len(tick.depth) == 5
    best = tick.best_bid
    assert best is not None
    assert best.bid_price > 0 and best.ask_price > 0
    assert best.ask_price >= best.bid_price, "crossed book at the top level"
    assert tick.ltp is not None and tick.ltp > 0


def test_atp_decodes_as_a_plausible_price_not_a_garbage_int(observed) -> None:  # type: ignore[no-untyped-def]
    """FINDINGS.md F-091 against live data.

    ATP mistyped as int32 still passes every size check -- both are 4 bytes.
    Only a value-level check catches it, and only real data makes that check
    meaningful.
    """
    ticks, _ = observed
    priced = [t for t in ticks if t.atp is not None and t.ltp is not None and t.ltp > 0]
    if not priced:
        pytest.skip("no priced packets in this sample")
    for tick in priced[:20]:
        assert tick.atp is not None and tick.ltp is not None
        assert 0 < tick.atp < 100_000, f"ATP {tick.atp} is not a plausible price"
        # ATP is a day average; it should sit in the same order of magnitude.
        assert 0.1 < tick.atp / tick.ltp < 10.0, f"ATP {tick.atp} vs LTP {tick.ltp}"


def test_packet_mix_matches_the_subscription_mode(observed) -> None:  # type: ignore[no-untyped-def]
    """FULL mode should yield FULL packets, plus the documented prev-close/OI."""
    ticks, _ = observed
    codes = Counter(t.code.name for t in ticks)
    assert codes["FULL"] > 0, f"expected FULL packets, got {dict(codes)}"
    assert "DISCONNECT" not in codes
