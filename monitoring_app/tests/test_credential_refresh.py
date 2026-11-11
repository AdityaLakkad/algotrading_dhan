"""autologin rotates the Dhan token (killing the old one) while the monitor runs."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from monitor.dhan import DhanError, DhanFeed, DhanRest


def _rest(handler, refresh) -> DhanRest:  # type: ignore[no-untyped-def]
    r = DhanRest("cid", "old-token", refresh=refresh)
    r.MIN_GAP = 0.0
    r._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return r


def test_rest_retries_once_with_rotated_token() -> None:
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.headers["access-token"])
        return httpx.Response(200, json={"data": ["2026-10-08"]}) if seen[-1] == "new-token" else httpx.Response(401)

    r = _rest(handler, lambda: ("cid", "new-token"))
    assert asyncio.run(r.expiries(13)) == [__import__("datetime").date(2026, 10, 8)]
    assert seen == ["old-token", "new-token"]


def test_rest_does_not_loop_when_token_unchanged() -> None:
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401)

    r = _rest(handler, lambda: ("cid", "old-token"))
    with pytest.raises(DhanError, match="token rejected"):
        asyncio.run(r.expiries(13))
    assert calls == 1


def test_rest_survives_unreadable_credentials() -> None:
    def boom() -> tuple[str, str]:
        raise OSError("env file missing")

    r = _rest(lambda req: httpx.Response(403), boom)
    with pytest.raises(DhanError, match="token rejected"):
        asyncio.run(r.expiries(13))


def test_feed_rebuilds_url_from_current_token() -> None:
    f = DhanFeed("cid", "old-token", refresh=lambda: ("cid", "new-token"))
    assert "old-token" in f._url
    f._reload_url()
    assert "new-token" in f._url and "old-token" not in f._url


def test_feed_keeps_url_when_refresh_fails() -> None:
    def boom() -> tuple[str, str]:
        raise OSError("env file missing")

    f = DhanFeed("cid", "old-token", refresh=boom)
    f._reload_url()
    assert "old-token" in f._url


_DH906 = {"errorType": "Order_Error", "errorCode": "DH-906", "errorMessage": "Invalid Token"}


def test_rest_reloads_on_dhan_400_invalid_token() -> None:
    """Dhan returns HTTP 400 + DH-906 (not 401) for a rotated token."""
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.headers["access-token"])
        return httpx.Response(200, json={"data": ["2026-10-08"]}) if seen[-1] == "new-token" else httpx.Response(400, json=_DH906)

    r = _rest(handler, lambda: ("cid", "new-token"))
    assert asyncio.run(r.expiries(13)) == [__import__("datetime").date(2026, 10, 8)]
    assert seen == ["old-token", "new-token"]


def test_rest_dh906_with_unchanged_token_reports_rejection() -> None:
    r = _rest(lambda req: httpx.Response(400, json=_DH906), lambda: ("cid", "old-token"))
    with pytest.raises(DhanError, match="token rejected"):
        asyncio.run(r.expiries(13))


def test_rest_other_400_is_not_treated_as_auth() -> None:
    reloads = 0

    def refresh() -> tuple[str, str]:
        nonlocal reloads
        reloads += 1
        return ("cid", "new-token")

    r = _rest(lambda req: httpx.Response(400, json={"errorCode": "DH-905", "errorMessage": "bad input"}), refresh)
    with pytest.raises(DhanError, match="HTTP 400"):
        asyncio.run(r.expiries(13))
    assert reloads == 0
