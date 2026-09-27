"""Dhan REST market data: option chain, expiries, historical candles.

PLAN.md Phase 1 task 3. Every field mapping lives in `data/normalize.py` and was
read off a real payload; this module is transport, throttling and honest
capability declaration.

**The 3-second chain throttle is not advisory.** `POST /v2/optionchain` is
capped at one request per three seconds, and the throttle stamps the call
*before* issuing it so a slow response cannot silently permit a faster rate.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta
from typing import Any

import httpx

from algoframework.core.clock import Clock
from algoframework.core.contracts import Availability, Candle, SourceCapabilities
from algoframework.core.errors import DataError
from algoframework.data.normalize import (
    NormalizedChain,
    normalize_candles,
    normalize_chain,
    normalize_expiries,
)
from algoframework.data.throttle import MinIntervalThrottle

API_BASE = "https://api.dhan.co/v2"
CHAIN_URL = f"{API_BASE}/optionchain"
EXPIRYLIST_URL = f"{API_BASE}/optionchain/expirylist"
INTRADAY_URL = f"{API_BASE}/charts/intraday"
HISTORICAL_URL = f"{API_BASE}/charts/historical"

#: One calendar day, for stamping daily-bar close times from their open stamp.
_DAY_SECONDS = 86_400

#: Dhan's documented cap on the option chain endpoint.
CHAIN_MIN_INTERVAL = timedelta(seconds=3)

#: Underlying scrip segment for index options.
IDX_SEGMENT = "IDX_I"

_INTERVAL_SECONDS = {"1": 60, "5": 300, "15": 900, "25": 1500, "60": 3600}

# ---------------------------------------------------------------------------
# Capabilities -- declared from the real payload, asserted against the fixture.
# ---------------------------------------------------------------------------

CHAIN_FIELDS: Mapping[str, Availability] = {
    "ltp": Availability.AVAILABLE,
    "prev_close": Availability.AVAILABLE,
    "bid": Availability.AVAILABLE,
    "ask": Availability.AVAILABLE,
    "bid_qty": Availability.AVAILABLE,
    "ask_qty": Availability.AVAILABLE,
    "oi": Availability.AVAILABLE,
    "oi_prev": Availability.AVAILABLE,
    "volume": Availability.AVAILABLE,
    "spot": Availability.AVAILABLE,
    "iv_broker": Availability.AVAILABLE,
    "broker_greeks": Availability.AVAILABLE,
    # Computed in-framework via BSM, never taken from the broker.
    "iv": Availability.DERIVED,
    "delta": Availability.DERIVED,
    # The chain payload carries NO timestamp of any kind. FINDINGS.md F-084.
    # Declaring this UNAVAILABLE is what lets the capability gate refuse a
    # strategy that needs exchange-time freshness, instead of handing it a
    # receive time wearing an exchange time's name.
    "ts_exchange": Availability.UNAVAILABLE,
    # No depth beyond top-of-book in this payload.
    "depth": Availability.UNAVAILABLE,
    "last_trade_time": Availability.UNAVAILABLE,
}


class DhanRestSource:
    """Chain, expiry and candle access over REST."""

    name = "dhan_rest"

    def __init__(
        self,
        client_id: str,
        access_token_reveal: str,
        *,
        clock: Clock,
        timeout: float = 20.0,
        client: httpx.Client | None = None,
    ) -> None:
        self._client_id = client_id
        self._token = access_token_reveal
        self._clock = clock
        self._timeout = timeout
        # A persistent connection pool: re-establishing TLS per request costs
        # more than the entire compute budget (WORKFLOW.md section 6).
        self._client = client or httpx.Client(timeout=timeout)
        self._chain_throttle = MinIntervalThrottle(CHAIN_MIN_INTERVAL, clock=clock)

    # -- capability -------------------------------------------------------

    def capabilities(self) -> SourceCapabilities:
        return SourceCapabilities(
            name=self.name,
            granularity=CHAIN_MIN_INTERVAL,
            fields=dict(CHAIN_FIELDS),
        )

    @property
    def chain_throttle(self) -> MinIntervalThrottle:
        return self._chain_throttle

    # -- transport --------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        return {
            "access-token": self._token,
            "client-id": self._client_id,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _post(self, url: str, body: Mapping[str, Any]) -> dict[str, Any]:
        try:
            response = self._client.post(url, json=dict(body), headers=self._headers())
        except httpx.HTTPError as exc:
            raise DataError(f"network error calling {url}: {exc}", reason="dhan_network") from exc

        if response.status_code == 429:
            raise DataError(
                f"{url} rate limited (429). The throttle is set to "
                f"{CHAIN_MIN_INTERVAL.total_seconds()}s; something bypassed it.",
                reason="dhan_rate_limited",
            )
        if response.status_code in (401, 403):
            raise DataError(
                f"{url} rejected the access token ({response.status_code}); "
                "run `python autologin.py check`",
                reason="dhan_token_rejected",
            )
        if response.status_code >= 400:
            raise DataError(
                f"{url} returned {response.status_code}: {response.text[:200]}",
                reason="dhan_http_error",
            )
        try:
            payload: dict[str, Any] = response.json()
        except ValueError as exc:
            raise DataError(f"{url} did not return JSON", reason="dhan_not_json") from exc
        return payload

    # -- reads ------------------------------------------------------------

    def expiries(self, underlying_scrip: int, *, segment: str = IDX_SEGMENT) -> tuple[date, ...]:
        payload = self._post(
            EXPIRYLIST_URL, {"UnderlyingScrip": underlying_scrip, "UnderlyingSeg": segment}
        )
        return normalize_expiries(payload)

    def chain(
        self,
        underlying_scrip: int,
        expiry: date,
        *,
        underlying: str,
        segment: str = IDX_SEGMENT,
    ) -> NormalizedChain:
        """Pull one option chain, respecting the 3s throttle.

        Refuses rather than sleeps when called too soon. A poll loop should ask
        `chain_throttle.time_until_ready()` and schedule itself; a library that
        silently blocks the caller for three seconds is a library that will one
        day block the feed thread.
        """
        wait = self._chain_throttle.time_until_ready()
        if wait > timedelta(0):
            raise DataError(
                f"option chain throttled: {wait.total_seconds():.2f}s remaining "
                f"of the {CHAIN_MIN_INTERVAL.total_seconds():.0f}s minimum interval",
                reason="chain_throttled",
            )

        # Stamp BEFORE the request. See MinIntervalThrottle.record_call.
        self._chain_throttle.record_call()
        ts_receive = self._clock.now()
        payload = self._post(
            CHAIN_URL,
            {
                "UnderlyingScrip": underlying_scrip,
                "UnderlyingSeg": segment,
                "Expiry": expiry.isoformat(),
            },
        )
        return normalize_chain(payload, underlying=underlying, expiry=expiry, ts_receive=ts_receive)

    def candles(
        self,
        security_id: str,
        *,
        segment: str,
        instrument: str,
        interval: str,
        start: date,
        end: date,
    ) -> tuple[Candle, ...]:
        if interval not in _INTERVAL_SECONDS:
            raise DataError(
                f"unsupported interval {interval!r}; Dhan accepts {sorted(_INTERVAL_SECONDS)}",
                reason="dhan_bad_interval",
            )
        payload = self._post(
            INTRADAY_URL,
            {
                "securityId": str(security_id),
                "exchangeSegment": segment,
                "instrument": instrument,
                "interval": interval,
                "fromDate": start.isoformat(),
                "toDate": end.isoformat(),
            },
        )
        return normalize_candles(payload, interval_seconds=_INTERVAL_SECONDS[interval])

    def daily(
        self,
        security_id: str,
        *,
        segment: str,
        instrument: str,
        start: date,
        end: date,
    ) -> tuple[Candle, ...]:
        """Daily OHLC bars from ``/v2/charts/historical``.

        The intraday endpoint only reaches back a few sessions; hv30 and
        yesterday's H/L/C need real daily history. Same columnar payload shape
        as ``candles()`` -- ``normalize_candles`` handles both -- with the bar
        stamped at its open, so the close stamp is open + one day.

        Not throttled here: ``/charts/historical`` is not the 3s-capped chain
        endpoint, and a caller pulls it once at session start, not in a loop.
        """
        payload = self._post(
            HISTORICAL_URL,
            {
                "securityId": str(security_id),
                "exchangeSegment": segment,
                "instrument": instrument,
                "expiryCode": 0,
                "fromDate": start.isoformat(),
                "toDate": end.isoformat(),
            },
        )
        return normalize_candles(payload, interval_seconds=_DAY_SECONDS)

    def close(self) -> None:
        self._client.close()
