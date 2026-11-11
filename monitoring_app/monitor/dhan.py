"""Async Dhan v2 access for the monitor -- REST (httpx.AsyncClient) and the
binary live-market-feed WebSocket (websockets asyncio client).

READ-ONLY. There is no order endpoint anywhere in this package.

Wire format: dhanhq.co/docs/v2/live-market-feed. Little-endian. Header is
code(u8) | msg_len(i16) | segment(u8) | security_id(i32).
"""

from __future__ import annotations

import asyncio
import json
import struct
import time as _time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx
import websockets
from websockets.exceptions import WebSocketException

IST = timezone(timedelta(hours=5, minutes=30))
API = "https://api.dhan.co/v2"
FEED = "wss://api-feed.dhan.co?version=2&token={token}&clientId={client}&authType=2"

# Exchange segment codes used in feed headers.
SEG_IDX = 0  # IDX_I
SEG_FNO = 2  # NSE_FNO
SEG_NAMES = {"IDX_I": SEG_IDX, "NSE_FNO": SEG_FNO}


class DhanError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------


class DhanRest:
    """Minimal async REST client. The option chain is capped by Dhan at one
    call per 3 s; `chain()` waits out that window itself."""

    CHAIN_GAP = 3.05

    def __init__(
        self,
        client_id: str,
        token: str,
        timeout: float = 15.0,
        refresh: Callable[[], tuple[str, str]] | None = None,
    ) -> None:
        # `refresh` re-reads credentials: autologin rotates the token (and kills the old
        # one) while this process is running, so a token read at startup goes stale.
        self._refresh = refresh
        self._headers = self._make_headers(client_id, token)
        self._http = httpx.AsyncClient(timeout=timeout)
        self._chain_lock = asyncio.Lock()
        self._last_chain = 0.0
        # Dhan's data APIs allow a handful of requests per second in total, so
        # concurrent fetches are spaced here rather than fired all at once.
        self._gate = asyncio.Lock()
        self._last_call = 0.0

    async def close(self) -> None:
        await self._http.aclose()

    MIN_GAP = 0.25  # seconds between any two REST calls

    @staticmethod
    def _make_headers(client_id: str, token: str) -> dict[str, str]:
        return {
            "access-token": token,
            "client-id": client_id,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _reload_credentials(self) -> bool:
        """Adopt a rotated token. True only if the stored token differs from the one in use."""
        if self._refresh is None:
            return False
        try:
            cid, tok = self._refresh()
        except Exception:  # noqa: BLE001 -- unreadable/missing env file: keep what we have
            return False
        if tok == self._headers["access-token"]:
            return False
        self._headers = self._make_headers(cid, tok)
        return True

    # Dhan reports a dead/rotated token as HTTP 400 with these codes, not only 401/403.
    _AUTH_ERROR_CODES = ("DH-901", "DH-906")

    @classmethod
    def _auth_rejected(cls, r: httpx.Response) -> bool:
        if r.status_code in (401, 403):
            return True
        return r.status_code == 400 and any(c in r.text for c in cls._AUTH_ERROR_CODES)

    async def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        reloaded = False
        for attempt in range(4):
            async with self._gate:
                wait = self.MIN_GAP - (_time.monotonic() - self._last_call)
                if wait > 0:
                    await asyncio.sleep(wait)
                self._last_call = _time.monotonic()
            try:
                r = await self._http.post(f"{API}{path}", json=body, headers=self._headers)
            except httpx.HTTPError as exc:
                raise DhanError(f"{path}: network error {type(exc).__name__}") from exc
            if self._auth_rejected(r) and not reloaded and self._reload_credentials():
                reloaded = True  # token was rotated under us: retry once with the new one
                continue
            if r.status_code != 429:
                break
            await asyncio.sleep(1.0 + attempt)  # bounded back-off, then give up
        if self._auth_rejected(r):
            raise DhanError(f"{path}: access token rejected ({r.status_code}) -- run `python autologin.py check`")
        if r.status_code == 429:
            raise DhanError(f"{path}: rate limited (429) after retries")
        if r.status_code >= 400:
            raise DhanError(f"{path}: HTTP {r.status_code} {r.text[:160]}")
        try:
            return r.json()  # type: ignore[no-any-return]
        except ValueError as exc:
            raise DhanError(f"{path}: response is not JSON") from exc

    async def expiries(self, scrip: int, seg: str = "IDX_I") -> list[date]:
        p = await self._post("/optionchain/expirylist", {"UnderlyingScrip": scrip, "UnderlyingSeg": seg})
        return sorted(date.fromisoformat(d) for d in p.get("data", []))

    async def chain(self, scrip: int, expiry: date, seg: str = "IDX_I") -> dict[str, Any]:
        async with self._chain_lock:
            wait = self.CHAIN_GAP - (_time.monotonic() - self._last_chain)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_chain = _time.monotonic()
            p = await self._post(
                "/optionchain",
                {"UnderlyingScrip": scrip, "UnderlyingSeg": seg, "Expiry": expiry.isoformat()},
            )
        data = p.get("data")
        if not isinstance(data, dict) or not data.get("oc"):
            raise DhanError(f"option chain payload malformed (status={p.get('status')!r})")
        return data

    async def intraday(self, security_id: str, seg: str, instrument: str, day: date, interval: str = "5") -> list[dict[str, Any]]:
        p = await self._post(
            "/charts/intraday",
            {
                "securityId": str(security_id),
                "exchangeSegment": seg,
                "instrument": instrument,
                "interval": interval,
                "fromDate": day.isoformat(),
                "toDate": (day + timedelta(days=1)).isoformat(),
            },
        )
        return _columns_to_bars(p, int(interval) * 60)

    async def daily(self, security_id: str, seg: str, instrument: str, start: date, end: date) -> list[dict[str, Any]]:
        p = await self._post(
            "/charts/historical",
            {
                "securityId": str(security_id),
                "exchangeSegment": seg,
                "instrument": instrument,
                "expiryCode": 0,
                "fromDate": start.isoformat(),
                "toDate": end.isoformat(),
            },
        )
        return _columns_to_bars(p, 86_400)


def _columns_to_bars(p: dict[str, Any], seconds: int) -> list[dict[str, Any]]:
    """Dhan returns parallel arrays stamped at the bar OPEN (genuine epoch)."""
    keys = ("open", "high", "low", "close", "volume", "timestamp")
    if any(k not in p for k in keys):
        return []
    n = len(p["timestamp"])
    if any(len(p[k]) != n for k in keys):
        raise DhanError("candle arrays have unequal lengths")
    out = []
    for i in range(n):
        t_open = datetime.fromtimestamp(float(p["timestamp"][i]), tz=IST)
        out.append({
            "ts_open": t_open,
            "ts_close": t_open + timedelta(seconds=seconds),
            "o": float(p["open"][i]),
            "h": float(p["high"][i]),
            "l": float(p["low"][i]),
            "c": float(p["close"][i]),
            "v": float(p["volume"][i] or 0),
        })
    return out


# ---------------------------------------------------------------------------
# WebSocket feed
# ---------------------------------------------------------------------------

_HDR = struct.Struct("<BhBi")
_SIZES = {2: 16, 4: 50, 5: 12, 6: 16, 8: 162, 50: 10}
# FULL (code 8) body, after the 8-byte header:
_FULL = struct.Struct("<fhifiiiiiiffff")
_DEPTH = struct.Struct("<iihhff")
_QUOTE = struct.Struct("<fhifiiiffff")
_IST_SHIFT = 19800  # feed "epoch" values are IST wall-clock seconds


@dataclass(slots=True)
class Tick:
    security_id: str
    segment: int
    code: int
    fields: dict[str, float] = field(default_factory=dict)
    ltt: datetime | None = None


def _feed_time(raw: int) -> datetime | None:
    return None if raw <= 0 else datetime.fromtimestamp(raw - _IST_SHIFT, tz=IST)


def decode_frame(buf: bytes) -> list[Tick]:
    """Decode every packet in one binary frame. Raises on mis-alignment rather
    than decoding garbage into plausible-looking prices."""
    out: list[Tick] = []
    off = 0
    while off < len(buf):
        if len(buf) - off < 8:
            raise DhanError("feed frame mis-aligned (short header)")
        code, _mlen, seg, sid = _HDR.unpack_from(buf, off)
        size = _SIZES.get(code)
        if size is None:
            raise DhanError(f"unknown feed code {code}; frame mis-aligned")
        if len(buf) - off < size:
            raise DhanError(f"feed packet code {code} truncated")
        body = off + 8
        t = Tick(security_id=str(sid), segment=seg, code=code)
        if code == 2:  # ticker
            ltp, ltt = struct.unpack_from("<fi", buf, body)
            t.fields["ltp"] = ltp
            t.ltt = _feed_time(ltt)
        elif code == 4:  # quote
            ltp, _ltq, ltt, _atp, vol, tsq, tbq, _o, _c, _h, _l = _QUOTE.unpack_from(buf, body)
            t.fields.update(ltp=ltp, volume=vol, total_sell_qty=tsq, total_buy_qty=tbq)
            t.ltt = _feed_time(ltt)
        elif code == 5:  # OI
            (oi,) = struct.unpack_from("<i", buf, body)
            t.fields["oi"] = oi
        elif code == 6:  # prev close
            pc, poi = struct.unpack_from("<fi", buf, body)
            t.fields.update(prev_close=pc, oi_prev=poi)
        elif code == 8:  # full
            (ltp, _ltq, ltt, _atp, vol, tsq, tbq, oi, _oh, _ol, o, _c, h, lo) = _FULL.unpack_from(buf, body)
            t.fields.update(ltp=ltp, volume=vol, total_sell_qty=tsq, total_buy_qty=tbq, oi=oi, day_open=o, day_high=h, day_low=lo)
            bq, aq, _bo, _ao, bp, ap = _DEPTH.unpack_from(buf, body + _FULL.size)
            t.fields.update(bid_qty=bq, ask_qty=aq, bid=bp, ask=ap)
            t.ltt = _feed_time(ltt)
        elif code == 50:
            (reason,) = struct.unpack_from("<h", buf, body)
            t.fields["disconnect"] = reason
        out.append(t)
        off += size
    return out


def subscribe_messages(instruments: list[tuple[str, str]], code: int = 21) -> list[str]:
    """RequestCode 21 = FULL (ltp, volume, OI, 5-level depth). 100 per message."""
    msgs = []
    for i in range(0, len(instruments), 100):
        chunk = instruments[i : i + 100]
        msgs.append(json.dumps({
            "RequestCode": code,
            "InstrumentCount": len(chunk),
            "InstrumentList": [{"ExchangeSegment": s, "SecurityId": str(x)} for s, x in chunk],
        }))
    return msgs


class DhanFeed:
    """Reconnecting async feed. `ticks()` yields decoded ticks forever; the
    subscription set can grow while running (ATM drift)."""

    def __init__(
        self,
        client_id: str,
        token: str,
        refresh: Callable[[], tuple[str, str]] | None = None,
    ) -> None:
        self._refresh = refresh
        self._url = FEED.format(token=token, client=client_id)
        self._wanted: set[tuple[str, str]] = set()
        self._sent: set[tuple[str, str]] = set()
        self._ws: Any = None
        self.connected = False
        self.reconnects = 0
        self.last_error: str | None = None
        self.gaps: list[tuple[datetime, datetime]] = []

    def _reload_url(self) -> None:
        """Rebuild the feed URL from the current credentials before each (re)connect."""
        if self._refresh is None:
            return
        try:
            cid, tok = self._refresh()
        except Exception:  # noqa: BLE001 -- unreadable/missing env file: keep the old URL
            return
        self._url = FEED.format(token=tok, client=cid)

    async def want(self, instruments: set[tuple[str, str]]) -> None:
        self._wanted |= instruments
        new = sorted(self._wanted - self._sent)
        if self._ws is not None and new:
            for m in subscribe_messages(new):
                await self._ws.send(m)
            self._sent |= set(new)

    async def ticks(self) -> AsyncIterator[Tick]:
        backoff = 0.5
        down_since: datetime | None = None
        while True:
            self._reload_url()
            try:
                async with websockets.connect(self._url, max_size=None, open_timeout=10, ping_interval=None) as ws:
                    self._ws, self._sent = ws, set()
                    self.connected, backoff = True, 0.5
                    if down_since is not None:
                        self.gaps.append((down_since, datetime.now(IST)))
                        self.reconnects += 1
                        down_since = None
                    await self.want(set())
                    while True:
                        frame = await asyncio.wait_for(ws.recv(), timeout=35)
                        if isinstance(frame, str):
                            self.last_error = f"text frame: {frame[:120]}"
                            continue
                        for t in decode_frame(frame):
                            if t.code == 50:
                                raise DhanError(f"server disconnect code {int(t.fields['disconnect'])}")
                            yield t
            except (OSError, TimeoutError, WebSocketException, DhanError) as exc:
                # The token is a URL query parameter: never put the URL in a message.
                self.last_error = f"{type(exc).__name__}: {str(exc)[:160]}".replace(self._url, "<feed-url>")
            finally:
                self._ws, self.connected = None, False
            down_since = down_since or datetime.now(IST)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 5.0)
