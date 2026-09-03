"""Live Dhan probes. Marked integration; excluded from `make test-fast`.

These are the only tests that touch the network and the only ones that need
credentials. They SKIP rather than fail when .dhan_env is absent, so CI stays
green on a machine with no secrets -- which is every CI machine.

Nothing here mutates the token. Rotation is exercised offline in
tests/unit/test_autologin_write.py; running RenewToken from a test suite would
expire the operator's live credential as a side effect of `make test`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from algoframework.core.clock import RealClock
from algoframework.core.secrets import load_env_file, resolve_secret
from algoframework.data.sources.dhan_auth import (
    DhanAuthError,
    DhanCredentials,
    assert_token_survives_session,
    decode_token,
    fetch_profile,
)

pytestmark = pytest.mark.integration

ENV_PATH = Path(__file__).resolve().parents[2] / ".dhan_env"


@pytest.fixture(scope="module")
def creds() -> DhanCredentials:
    """Live credentials, or a skip.

    A rejected token SKIPS rather than fails, because an expired credential is
    not a code defect and `make check` must keep meaning "the code is correct".
    The loud failure for a stale token lives in `autologin.py check` (`make
    token`), which exits non-zero and is what the 08:40 cron watches. Mixing
    the two signals means a red suite every morning, and a red suite every
    morning is a suite nobody reads.
    """
    if not ENV_PATH.exists():
        pytest.skip(".dhan_env not present; live probes skipped")
    env = load_env_file(ENV_PATH, required=False)
    client = resolve_secret("DHAN_CLIENT_ID", env_file=env, required=False)
    token = resolve_secret("DHAN_ACCESS_TOKEN", env_file=env, required=False)
    if not client or not token:
        pytest.skip("DHAN_CLIENT_ID / DHAN_ACCESS_TOKEN not set")

    creds = DhanCredentials(client_id=client.reveal(), access_token=token)
    try:
        fetch_profile(creds)
    except DhanAuthError as exc:
        pytest.skip(f"token not usable ({exc.reason}); run `python autologin.py check`")
    return creds


def test_token_is_accepted_by_the_server(creds: DhanCredentials) -> None:
    """the strategy spec layer 4: the live probe."""
    profile = fetch_profile(creds)
    assert profile.client_id == creds.client_id


def test_derivatives_segment_is_active(creds: DhanCredentials) -> None:
    """NIFTY options are segment D. Without it, nothing else matters."""
    assert "D" in [s.strip() for s in fetch_profile(creds).active_segment.split(",")]


def test_market_data_plan_is_active(creds: DhanCredentials) -> None:
    """A live token with a dead data plan is a feed outage, not an auth failure.

    Phase 1's WS feed depends on this, and it expires on its own schedule --
    separately from the token.
    """
    assert fetch_profile(creds).data_plan.lower() == "active"


def test_jwt_expiry_agrees_with_the_server(creds: DhanCredentials) -> None:
    """If these disagree, our scheduling is built on the wrong number."""
    info = decode_token(creds.access_token)
    server = fetch_profile(creds).token_validity  # "28/08/2026 11:27"
    assert info.expires_at.strftime("%d/%m/%Y %H:%M") == server


def test_token_survives_todays_session(creds: DhanCredentials) -> None:
    """The operational check. Fails on the morning a renewal was missed."""
    assert_token_survives_session(decode_token(creds.access_token), clock=RealClock())
