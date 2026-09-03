"""Dhan token introspection, the session guard, and TOTP.

No network: every case here is either pure computation or a synthetic token.
The live probe is exercised in tests/integration.
"""

from __future__ import annotations

import base64
import json
from datetime import timedelta

import pytest

from algoframework.core.clock import IST, SimClock, ist_at
from algoframework.core.secrets import Secret
from algoframework.data.sources.dhan_auth import (
    DhanAuthError,
    DhanCredentials,
    TokenExpiredError,
    TokenTooShortError,
    assert_token_survives_session,
    decode_token,
    totp_now,
)


def make_token(
    *, iat: float, exp: float, client_id: str = "1109345479", consumer: str = "SELF"
) -> Secret:
    """A structurally real JWT with a junk signature. We never verify it."""

    def seg(obj: dict[str, object]) -> str:
        raw = json.dumps(obj).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    header = seg({"alg": "HS256", "typ": "JWT"})
    payload = seg(
        {
            "iat": iat,
            "exp": exp,
            "dhanClientId": client_id,
            "tokenConsumerType": consumer,
            "partnerId": "",
            "iss": "dhan",
        }
    )
    return Secret(f"{header}.{payload}.notarealsignature")


# --- introspection -------------------------------------------------------


def test_decodes_claims() -> None:
    issued = ist_at(2026, 8, 27, 11, 27, 19)
    expires = issued + timedelta(hours=24)
    info = decode_token(make_token(iat=issued.timestamp(), exp=expires.timestamp()))
    assert info.client_id == "1109345479"
    assert info.consumer_type == "SELF"
    assert info.issued_at == issued
    assert info.expires_at == expires


def test_claims_are_in_ist_not_utc() -> None:
    """I2's failure mode applied to auth: a UTC read shifts expiry by 5h30."""
    expires = ist_at(2026, 8, 28, 11, 27, 19)
    info = decode_token(make_token(iat=expires.timestamp() - 86400, exp=expires.timestamp()))
    assert info.expires_at.tzinfo is IST
    assert info.expires_at.strftime("%H:%M") == "11:27"


@pytest.mark.parametrize("bad", ["", "notajwt", "only.two", "a.b.c.d"])
def test_malformed_token_refuses_loudly(bad: str) -> None:
    with pytest.raises(DhanAuthError):
        decode_token(Secret(bad))


def test_token_without_exp_claim_refuses() -> None:
    payload = base64.urlsafe_b64encode(json.dumps({"iat": 1}).encode()).decode().rstrip("=")
    with pytest.raises(DhanAuthError, match="exp"):
        decode_token(Secret(f"aGVhZGVy.{payload}.sig"))


# --- the session guard: the failure that actually bites -------------------


def test_token_expiring_midsession_is_refused_at_preflight() -> None:
    """The real case: issued 11:27, so it dies with the market open.

    This is exactly the token on this machine today. At 09:00 tomorrow it is
    valid, unexpired and accepted by the server -- and it will still take the
    system down at 11:27 with a position open.
    """
    expires = ist_at(2026, 8, 28, 11, 27)
    info = decode_token(make_token(iat=expires.timestamp() - 86400, exp=expires.timestamp()))
    clock = SimClock(ist_at(2026, 8, 28, 9, 0))  # preflight, market not yet open

    assert not info.is_expired(clock.now())  # valid right now...
    with pytest.raises(TokenTooShortError, match="before the session ends"):
        assert_token_survives_session(info, clock=clock)  # ...and still refused


def test_token_lasting_past_close_is_accepted() -> None:
    expires = ist_at(2026, 8, 28, 16, 30)
    info = decode_token(make_token(iat=expires.timestamp() - 86400, exp=expires.timestamp()))
    assert_token_survives_session(info, clock=SimClock(ist_at(2026, 8, 28, 9, 0)))


def test_expired_token_raises_the_expired_error_not_the_short_one() -> None:
    """Different errors because the recovery differs: renew vs cold login."""
    expires = ist_at(2026, 8, 27, 10, 0)
    info = decode_token(make_token(iat=expires.timestamp() - 86400, exp=expires.timestamp()))
    with pytest.raises(TokenExpiredError):
        assert_token_survives_session(info, clock=SimClock(ist_at(2026, 8, 28, 9, 0)))


def test_after_hours_the_guard_stops_complaining() -> None:
    """At 16:00 there is no session left to protect today."""
    expires = ist_at(2026, 8, 28, 20, 0)
    info = decode_token(make_token(iat=expires.timestamp() - 3600, exp=expires.timestamp()))
    assert_token_survives_session(info, clock=SimClock(ist_at(2026, 8, 28, 16, 30)))


def test_margin_is_applied_before_the_close() -> None:
    """A token dying at 15:35 leaves no room to flatten. 30 min margin."""
    expires = ist_at(2026, 8, 28, 15, 35)
    info = decode_token(make_token(iat=expires.timestamp() - 86400, exp=expires.timestamp()))
    with pytest.raises(TokenTooShortError):
        assert_token_survives_session(info, clock=SimClock(ist_at(2026, 8, 28, 9, 0)))


# --- TOTP ----------------------------------------------------------------

RFC_SECRET = Secret("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ")  # RFC 6238 "12345678901234567890"


@pytest.mark.parametrize(
    ("at", "expected"),
    [
        (59, "94287082"),
        (1111111109, "07081804"),
        (1234567890, "89005924"),
        (2000000000, "69279037"),
    ],
)
def test_totp_matches_rfc_6238_vectors(at: int, expected: str) -> None:
    """RFC 6238 Appendix B, SHA-1. Implemented from stdlib -- no pyotp."""
    assert totp_now(RFC_SECRET, at=at, digits=8) == expected


def test_totp_is_six_digits_by_default() -> None:
    code = totp_now(RFC_SECRET, at=59)
    assert len(code) == 6 and code.isdigit()


def test_totp_rolls_at_the_period_boundary() -> None:
    assert totp_now(RFC_SECRET, at=29) == totp_now(RFC_SECRET, at=0)
    assert totp_now(RFC_SECRET, at=30) != totp_now(RFC_SECRET, at=0)


def test_bad_base32_secret_refuses_with_a_useful_message() -> None:
    with pytest.raises(DhanAuthError, match="base32"):
        totp_now(Secret("not!valid!base32"))


def test_lowercase_and_spaced_secret_is_accepted() -> None:
    """Authenticator apps display secrets in spaced lowercase groups."""
    spaced = Secret("gezd gnbv gy3t qojq gezd gnbv gy3t qojq")
    assert totp_now(spaced, at=59, digits=8) == "94287082"


# --- credentials ---------------------------------------------------------


def test_cold_login_requires_both_pin_and_totp() -> None:
    token = make_token(iat=0, exp=1)
    assert not DhanCredentials("1", token).can_cold_login
    assert not DhanCredentials("1", token, pin=Secret("1234")).can_cold_login
    assert not DhanCredentials("1", token, totp_secret=RFC_SECRET).can_cold_login
    assert DhanCredentials("1", token, pin=Secret("1234"), totp_secret=RFC_SECRET).can_cold_login


def test_headers_do_not_stringify_the_secret() -> None:
    """headers() must call .reveal(); an accidental f-string would send '<redacted>'."""
    creds = DhanCredentials("1109345479", make_token(iat=0, exp=1))
    assert creds.headers()["access-token"].count(".") == 2
    assert "<redacted>" not in creds.headers()["access-token"]


# --- response parsing: the bug that cost a live token --------------------


def test_extract_token_accepts_every_spelling_dhan_uses() -> None:
    """docs/FINDINGS.md F-082.

    /v2/RenewToken returns `token`; other flows are documented as
    `accessToken`. Guessing one and raising on the rest discards a token that
    has already cost you the old one -- which is unrecoverable without TOTP.
    """
    from algoframework.data.sources.dhan_auth import _extract_token

    for key in ("token", "accessToken", "access_token", "jwt"):
        got = _extract_token({key: "a.b.c", "createTime": "x", "expiryTime": "y"}, endpoint="t")
        assert got.reveal() == "a.b.c"


def test_extract_token_reports_the_keys_it_actually_saw() -> None:
    """A 200 with no token must name what came back, or you cannot debug it."""
    from algoframework.data.sources.dhan_auth import _extract_token

    with pytest.raises(DhanAuthError, match=r"createTime.*expiryTime|expiryTime"):
        _extract_token({"createTime": "x", "expiryTime": "y"}, endpoint="RenewToken")


def test_extract_token_warns_that_the_old_token_is_spent() -> None:
    """The message must say the failure is not recoverable by retrying."""
    from algoframework.data.sources.dhan_auth import _extract_token

    with pytest.raises(DhanAuthError, match="spent"):
        _extract_token({"nope": 1}, endpoint="RenewToken")


def test_real_renew_response_shape_parses() -> None:
    """The exact payload the live endpoint returned on 2026-08-27."""
    from algoframework.data.sources.dhan_auth import _extract_token

    live_shape = {
        "token": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig",
        "createTime": "2026-08-27 16:10:00",
        "expiryTime": "2026-08-28 16:10:00",
    }
    assert _extract_token(live_shape, endpoint="RenewToken").reveal().count(".") == 2
