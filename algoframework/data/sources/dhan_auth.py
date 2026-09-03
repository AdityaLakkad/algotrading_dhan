"""DhanHQ v2 authentication: introspection, renewal, and cold login.

Three ways a SELF (non-partner) account can obtain an access token, verified
against dhanhq.co/docs/v2/authentication on 2026-08-27:

  1. **Manual** -- web.dhan.co -> My Profile -> Access DhanHQ APIs. 24h validity.
  2. **RenewToken** -- ``GET /v2/RenewToken`` with a still-valid token. Returns a
     fresh 24h token and **expires the current one**. Fully unattended, but only
     works while a live token exists: miss the window and this path is closed.
  3. **TOTP login** -- ``POST auth.dhan.co/app/generateAccessToken`` with client
     id, PIN and a TOTP code. Needs TOTP enabled on the account. This is the
     only path that recovers from a *dead* token without a human, which is what
     makes unattended operation actually durable rather than merely usual.

The design consequence: **renewal is the routine path, TOTP is the recovery
path.** A rotator with only renewal is one missed cron run away from needing a
person, and the person is asleep at 08:40.

TOTP is implemented here from RFC 6238 with ``hmac`` and ``struct`` -- about
fifteen lines -- rather than adding ``pyotp``. GUARDRAILS.md section 2: every
dependency is attack surface, and a credential-generating dependency doubly so.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import struct
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import httpx

from algoframework.core.clock import IST, Clock, RealClock
from algoframework.core.errors import AlgoFrameworkError
from algoframework.core.secrets import Secret

API_BASE = "https://api.dhan.co/v2"
AUTH_BASE = "https://auth.dhan.co"

#: the strategy spec layer 4 uses /fundlimit as the live probe;
#: /profile additionally returns tokenValidity, so it is the better check.
PROFILE_URL = f"{API_BASE}/profile"
FUNDLIMIT_URL = f"{API_BASE}/fundlimit"
RENEW_URL = f"{API_BASE}/RenewToken"
TOTP_LOGIN_URL = f"{AUTH_BASE}/app/generateAccessToken"

DEFAULT_TIMEOUT = 20.0


class DhanAuthError(AlgoFrameworkError):
    reason = "dhan_auth_failed"


class TokenExpiredError(DhanAuthError):
    reason = "dhan_token_expired"


class TokenTooShortError(DhanAuthError):
    """The token is valid now but dies before the trading session ends.

    This is its own error type because it is the failure that actually bites:
    a token that passes preflight at 09:00 and expires at 11:27 takes the
    system down mid-session, with a position open and no way to place the
    closing order.
    """

    reason = "dhan_token_expires_midsession"


# ---------------------------------------------------------------------------
# Token introspection
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TokenInfo:
    """Claims read from the access token.

    The signature is NOT verified -- we do not hold Dhan's key, and the server
    is the authority. This is introspection for scheduling, not authentication:
    it answers "when does this die" without a network call.
    """

    client_id: str
    issued_at: datetime
    expires_at: datetime
    consumer_type: str
    partner_id: str

    def seconds_remaining(self, now: datetime) -> float:
        return (self.expires_at - now).total_seconds()

    def is_expired(self, now: datetime) -> bool:
        return now >= self.expires_at

    def expires_before(self, cutoff: datetime) -> bool:
        return self.expires_at < cutoff


def decode_token(token: Secret) -> TokenInfo:
    """Read the JWT payload. Raises if it is not a readable Dhan token."""
    raw = token.reveal()
    parts = raw.split(".")
    if len(parts) != 3:
        raise DhanAuthError(
            f"access token is not a JWT ({len(parts)} segment(s)); "
            "it may be truncated or wrapped in quotes",
            reason="dhan_token_malformed",
        )
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        claims: dict[str, Any] = json.loads(base64.urlsafe_b64decode(padded))
    except (ValueError, binascii.Error) as exc:
        raise DhanAuthError(f"could not decode token payload: {exc}") from exc

    for required in ("exp", "iat"):
        if required not in claims:
            raise DhanAuthError(f"token payload has no {required!r} claim")

    return TokenInfo(
        client_id=str(claims.get("dhanClientId", "")),
        issued_at=datetime.fromtimestamp(claims["iat"], tz=IST),
        expires_at=datetime.fromtimestamp(claims["exp"], tz=IST),
        consumer_type=str(claims.get("tokenConsumerType", "")),
        partner_id=str(claims.get("partnerId", "")),
    )


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DhanCredentials:
    """What we hold. ``pin`` and ``totp_secret`` are optional.

    Without them, a dead token needs a human at web.dhan.co. With them, the
    system can recover unattended -- at the cost of the file being sufficient
    to log in. That is a real tradeoff and it is the operator's to make; see
    docs/FINDINGS.md F-079.
    """

    client_id: str
    access_token: Secret
    pin: Secret | None = None
    totp_secret: Secret | None = None

    @property
    def can_cold_login(self) -> bool:
        return self.pin is not None and self.totp_secret is not None

    def headers(self) -> dict[str, str]:
        return {
            "access-token": self.access_token.reveal(),
            "client-id": self.client_id,
            "Accept": "application/json",
        }


# ---------------------------------------------------------------------------
# TOTP -- RFC 6238, stdlib only
# ---------------------------------------------------------------------------


def totp_now(
    secret: Secret,
    *,
    at: float | None = None,
    clock: Clock | None = None,
    digits: int = 6,
    period: int = 30,
) -> str:
    """Current TOTP code for a base32 secret.

    RFC 6238 with SHA-1, which is what authenticator apps use. Implemented here
    rather than pulling in ``pyotp``: it is fifteen lines, and a dependency that
    can mint credentials is the last one worth adding casually.

    Time comes from the injected ``Clock`` (GUARDRAILS.md I2), not from
    ``time.time()``. That is not pedantry here -- TOTP is a pure function of the
    wall clock, so a host whose clock has drifted more than 30 seconds produces
    codes the server rejects, and the resulting "login failed" says nothing
    about the real cause. Routing through the Clock means the same drift that
    preflight already checks for is the one TOTP depends on.
    """
    raw = secret.reveal().strip().replace(" ", "").upper()
    raw += "=" * (-len(raw) % 8)
    try:
        key = base64.b32decode(raw, casefold=True)
    except binascii.Error as exc:
        raise DhanAuthError(
            "TOTP secret is not valid base32 (expect the string the "
            "authenticator app showed you at setup)",
            reason="dhan_totp_secret_malformed",
        ) from exc

    epoch = at if at is not None else (clock or RealClock()).now().timestamp()
    counter = int(epoch // period)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(code % (10**digits)).zfill(digits)


# ---------------------------------------------------------------------------
# Network calls
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ProfileInfo:
    """What ``/v2/profile`` tells us. Note ``data_validity`` is separate from
    token validity: the market-data plan expires on its own schedule, and a
    live token with a dead data plan is a feed outage, not an auth failure."""

    client_id: str
    token_validity: str
    active_segment: str
    data_plan: str
    data_validity: str
    raw: dict[str, Any]


def _request(method: str, url: str, headers: dict[str, str], *, timeout: float) -> dict[str, Any]:
    try:
        response = httpx.request(method, url, headers=headers, timeout=timeout)
    except httpx.HTTPError as exc:
        # Specific type, not a bare Exception. GUARDRAILS.md section 2 rule 6.
        raise DhanAuthError(f"network error calling {url}: {exc}", reason="dhan_network") from exc

    if response.status_code in (401, 403):
        raise TokenExpiredError(
            f"{url} returned {response.status_code}; the access token is rejected",
        )
    if response.status_code >= 400:
        raise DhanAuthError(
            f"{url} returned {response.status_code}: {response.text[:200]}",
            reason="dhan_http_error",
        )
    try:
        payload: dict[str, Any] = response.json()
    except ValueError as exc:
        raise DhanAuthError(f"{url} did not return JSON") from exc
    return payload


def fetch_profile(creds: DhanCredentials, *, timeout: float = DEFAULT_TIMEOUT) -> ProfileInfo:
    """Live probe. Confirms the token is accepted by the server, not just unexpired."""
    data = _request("GET", PROFILE_URL, creds.headers(), timeout=timeout)
    return ProfileInfo(
        client_id=str(data.get("dhanClientId", "")),
        token_validity=str(data.get("tokenValidity", "")),
        active_segment=str(data.get("activeSegment", "")),
        data_plan=str(data.get("dataPlan", "")),
        data_validity=str(data.get("dataValidity", "")),
        raw=data,
    )


#: Dhan is not consistent about this key across endpoints: /v2/RenewToken
#: returns ``token`` (alongside ``createTime`` and ``expiryTime``), while other
#: flows are documented as ``accessToken``. Verified against the live endpoint
#: on 2026-08-27 -- see docs/FINDINGS.md F-082. Accept every spelling: guessing
#: one and raising on the others discards a token that has ALREADY cost you the
#: old one, which is unrecoverable without TOTP.
_TOKEN_KEYS: tuple[str, ...] = ("token", "accessToken", "access_token", "jwt")


def _extract_token(data: dict[str, Any], *, endpoint: str) -> Secret:
    """Pull the token out of a response, whatever Dhan chose to call it."""
    for key in _TOKEN_KEYS:
        value = data.get(key)
        if value:
            return Secret(str(value))
    raise DhanAuthError(
        f"{endpoint} returned 200 but no recognised token key; keys were {sorted(data)}. "
        "The old token is now spent -- recover with `autologin.py set` or TOTP cold login.",
        reason="dhan_no_token_in_response",
    )


def renew_token(creds: DhanCredentials, *, timeout: float = DEFAULT_TIMEOUT) -> Secret:
    """``GET /v2/RenewToken``. Returns a fresh 24h token.

    **This expires the current token.** The caller MUST persist the result
    before doing anything else -- losing the response means losing access until
    a human regenerates one (or until TOTP cold login runs).
    """
    headers = {
        "access-token": creds.access_token.reveal(),
        "dhanClientId": creds.client_id,
        "Accept": "application/json",
    }
    data = _request("GET", RENEW_URL, headers, timeout=timeout)
    return _extract_token(data, endpoint="RenewToken")


def login_with_totp(
    client_id: str,
    pin: Secret,
    totp_secret: Secret,
    *,
    clock: Clock | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> Secret:
    """Cold login. Works with no existing token -- the recovery path."""
    params = {
        "dhanClientId": client_id,
        "pin": pin.reveal(),
        "totp": totp_now(totp_secret, clock=clock),
    }
    try:
        response = httpx.post(
            TOTP_LOGIN_URL, params=params, timeout=timeout, headers={"Accept": "application/json"}
        )
    except httpx.HTTPError as exc:
        raise DhanAuthError(
            f"network error during TOTP login: {exc}", reason="dhan_network"
        ) from exc

    if response.status_code >= 400:
        raise DhanAuthError(
            f"TOTP login returned {response.status_code}: {response.text[:200]}",
            reason="dhan_totp_login_failed",
        )
    return _extract_token(response.json(), endpoint="generateAccessToken")


# ---------------------------------------------------------------------------
# The session guard
# ---------------------------------------------------------------------------

#: the strategy spec / GUARDRAILS.md section 4: engine stop 15:30 IST.
#: A token must outlive the session it starts, with margin.
SESSION_END = (15, 30)
DEFAULT_MARGIN = timedelta(minutes=30)


def session_end_today(clock: Clock | None = None) -> datetime:
    now = (clock or RealClock()).now()
    return now.replace(hour=SESSION_END[0], minute=SESSION_END[1], second=0, microsecond=0)


def assert_token_survives_session(
    info: TokenInfo, *, clock: Clock | None = None, margin: timedelta = DEFAULT_MARGIN
) -> None:
    """Refuse a token that dies before the session does.

    This is the check that makes a 24h token safe to run on. A token issued at
    11:27 passes every "is it valid" test at 09:00 tomorrow and then expires
    with the market open. Preflight must catch that at 09:00, not discover it
    at 11:27.
    """
    now = (clock or RealClock()).now()
    if info.is_expired(now):
        raise TokenExpiredError(f"access token expired at {info.expires_at.isoformat()}")

    cutoff = session_end_today(clock) + margin
    if now > cutoff:
        return  # after hours; nothing left to protect today

    if info.expires_before(cutoff):
        raise TokenTooShortError(
            f"access token expires {info.expires_at.strftime('%H:%M')} IST, before the "
            f"session ends ({cutoff.strftime('%H:%M')}). Renew before starting: "
            "python autologin.py renew",
        )
