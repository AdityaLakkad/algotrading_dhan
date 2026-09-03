"""DhanHQ v2 live market feed -- binary wire protocol.

**Pure decoding. No sockets, no I/O, no dependencies beyond the stdlib.**

Split from the transport deliberately. The wire format is where the subtle,
silent bugs live -- an offset off by two decodes a valid-looking price from the
wrong field forever -- and separating it means the whole risky part is testable
without a network, a token, or an open market.

Layout transcribed from dhanhq.co/docs/v2/live-market-feed (read 2026-08-27).
The documentation's byte tables are 1-indexed and internally inconsistent -- it
lists the 8-byte header as "Bytes 0-8", which is nine positions -- so the
offsets here are derived from the FIELD SIZES and cross-checked against the
documented packet totals (16 / 50 / 12 / 16 / 162 / 10). Every packet also
carries its own declared length, and ``decode_packets`` asserts the declared
length matches the computed one, so a transcription error surfaces on the first
real packet instead of becoming a plausible wrong number.

Everything is **little-endian**.
"""

from __future__ import annotations

import struct
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from enum import IntEnum

from algoframework.core.clock import IST
from algoframework.core.errors import DataError

# ---------------------------------------------------------------------------
# Header
# ---------------------------------------------------------------------------

HEADER_SIZE = 8
#: code(u8) | message_length(i16) | exchange_segment(u8) | security_id(i32)
_HEADER = struct.Struct("<BhBi")


class FeedCode(IntEnum):
    """Feed response codes."""

    TICKER = 2
    QUOTE = 4
    OI = 5
    PREV_CLOSE = 6
    FULL = 8
    DISCONNECT = 50


#: Total packet size (header included) per code, from the documented tables.
PACKET_SIZE: dict[FeedCode, int] = {
    FeedCode.TICKER: 16,
    FeedCode.QUOTE: 50,
    FeedCode.OI: 12,
    FeedCode.PREV_CLOSE: 16,
    FeedCode.FULL: 162,
    FeedCode.DISCONNECT: 10,
}

#: 805 = a sixth connection was opened, so the oldest was dropped. Documented
#: explicitly because it is the one an operator will actually see, and it means
#: "something else is using your account", not "the network broke".
DISCONNECT_REASONS: dict[int, str] = {
    805: "more than 5 websocket connections; the oldest was disconnected",
}


@dataclass(frozen=True, slots=True)
class Header:
    code: int
    message_length: int
    exchange_segment: int
    security_id: str  # str, to match Instrument.security_id (FINDINGS.md F-088)


# ---------------------------------------------------------------------------
# Payloads
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DepthLevel:
    bid_qty: int
    ask_qty: int
    bid_orders: int
    ask_orders: int
    bid_price: float
    ask_price: float


@dataclass(frozen=True, slots=True)
class Tick:
    """A decoded market packet.

    One type for every packet shape rather than six, because the consumer wants
    "what do I now know about this instrument" and every field is already
    optional -- a Ticker packet simply knows less than a Full one. Absent means
    *this packet did not carry it*, never zero.
    """

    security_id: str
    exchange_segment: int
    code: FeedCode
    ltp: float | None = None
    last_trade_time: datetime | None = None
    last_trade_qty: int | None = None
    atp: float | None = None
    volume: int | None = None
    total_sell_qty: int | None = None
    total_buy_qty: int | None = None
    oi: int | None = None
    oi_day_high: int | None = None
    oi_day_low: int | None = None
    day_open: float | None = None
    day_close: float | None = None
    day_high: float | None = None
    day_low: float | None = None
    prev_close: float | None = None
    prev_oi: int | None = None
    depth: tuple[DepthLevel, ...] = ()
    disconnect_code: int | None = None

    @property
    def best_bid(self) -> DepthLevel | None:
        return self.depth[0] if self.depth else None


# ---------------------------------------------------------------------------
# Payload layouts, declared as (field_name, struct_char) pairs.
#
# The format string is DERIVED from these rather than written by hand. Hand-
# written format strings drift from the field order they are unpacked into, and
# the drift is invisible: int32 and float32 are both four bytes, so a mistyped
# field passes every length check while decoding a garbage value from the right
# offset. That exact bug was present here on first writing -- ATP typed as `i`
# instead of `f` in both QUOTE and FULL -- and the packet-size assertions did
# not catch it. Declaring names alongside types makes the unpack order and the
# format string one thing instead of two things that must agree.
# ---------------------------------------------------------------------------

_LayoutField = tuple[str, str]


def _layout(fields: tuple[_LayoutField, ...]) -> tuple[struct.Struct, tuple[str, ...]]:
    return struct.Struct("<" + "".join(t for _, t in fields)), tuple(n for n, _ in fields)


TICKER_FIELDS: tuple[_LayoutField, ...] = (("ltp", "f"), ("ltt", "i"))
PREV_CLOSE_FIELDS: tuple[_LayoutField, ...] = (("prev_close", "f"), ("prev_oi", "i"))
OI_FIELDS: tuple[_LayoutField, ...] = (("oi", "i"),)
QUOTE_FIELDS: tuple[_LayoutField, ...] = (
    ("ltp", "f"),
    ("ltq", "h"),
    ("ltt", "i"),
    ("atp", "f"),
    ("volume", "i"),
    ("total_sell_qty", "i"),
    ("total_buy_qty", "i"),
    ("day_open", "f"),
    ("day_close", "f"),
    ("day_high", "f"),
    ("day_low", "f"),
)
FULL_FIELDS: tuple[_LayoutField, ...] = (
    ("ltp", "f"),
    ("ltq", "h"),
    ("ltt", "i"),
    ("atp", "f"),
    ("volume", "i"),
    ("total_sell_qty", "i"),
    ("total_buy_qty", "i"),
    ("oi", "i"),
    ("oi_day_high", "i"),
    ("oi_day_low", "i"),
    ("day_open", "f"),
    ("day_close", "f"),
    ("day_high", "f"),
    ("day_low", "f"),
)
DEPTH_FIELDS: tuple[_LayoutField, ...] = (
    ("bid_qty", "i"),
    ("ask_qty", "i"),
    ("bid_orders", "h"),
    ("ask_orders", "h"),
    ("bid_price", "f"),
    ("ask_price", "f"),
)

_TICKER, _TICKER_NAMES = _layout(TICKER_FIELDS)
_PREV_CLOSE, _PREV_CLOSE_NAMES = _layout(PREV_CLOSE_FIELDS)
_OI, _OI_NAMES = _layout(OI_FIELDS)
_QUOTE, _QUOTE_NAMES = _layout(QUOTE_FIELDS)
_FULL, _FULL_NAMES = _layout(FULL_FIELDS)
_DEPTH_LEVEL, _DEPTH_NAMES = _layout(DEPTH_FIELDS)
DEPTH_LEVELS = 5
_DEPTH_SIZE = _DEPTH_LEVEL.size * DEPTH_LEVELS
_DISCONNECT = struct.Struct("<h")


#: The WS feed's "EPOCH" timestamps are NOT Unix epoch. Verified against the
#: live feed on 2026-08-27: a packet received at 14:57:14 IST carried
#: 1787842634, which renders as 20:27:14 in IST and **14:57:14 in UTC**. The
#: value is IST wall-clock seconds wearing an epoch's label -- already shifted
#: by +05:30.
#:
#: The charts REST endpoint uses a GENUINE epoch (FINDINGS.md F-087). Two
#: conventions, one broker, both documented as "EPOCH". See F-092.
IST_OFFSET_SECONDS = 19800  # +05:30


def _feed_time_to_ist(raw: int) -> datetime | None:
    """Decode a feed timestamp, correcting for the IST-shifted epoch.

    Getting this wrong is the strategy spec's failure mode in reverse:
    instead of stamping a 10:15 scan as 04:45, it stamps every quote 5.5 hours
    in the FUTURE. Nothing would raise. The staleness gate would compute a
    negative age and pass everything forever, and any bar built on these
    timestamps would land in the evening.

    Zero means "no trade yet today", not 1970 -- returning None keeps that
    distinction instead of putting an epoch-zero datetime into the staleness
    gate, where it would read as infinitely stale.
    """
    if raw <= 0:
        return None
    return datetime.fromtimestamp(raw - IST_OFFSET_SECONDS, tz=IST)


def decode_header(buf: bytes, offset: int = 0) -> Header:
    if len(buf) - offset < HEADER_SIZE:
        raise DataError(
            f"buffer too short for a feed header: {len(buf) - offset} bytes",
            reason="ws_short_header",
        )
    code, message_length, segment, security_id = _HEADER.unpack_from(buf, offset)
    return Header(
        code=code,
        message_length=message_length,
        exchange_segment=segment,
        security_id=str(security_id),
    )


def decode_packet(buf: bytes, offset: int, header: Header) -> Tick:
    """Decode one packet's payload. ``offset`` points at the packet start."""
    code = FeedCode(header.code)
    body = offset + HEADER_SIZE
    sid = header.security_id
    seg = header.exchange_segment

    if code is FeedCode.TICKER:
        v = dict(zip(_TICKER_NAMES, _TICKER.unpack_from(buf, body), strict=True))
        return Tick(
            security_id=sid,
            exchange_segment=seg,
            code=code,
            ltp=v["ltp"],
            last_trade_time=_feed_time_to_ist(v["ltt"]),
        )

    if code is FeedCode.PREV_CLOSE:
        v = dict(zip(_PREV_CLOSE_NAMES, _PREV_CLOSE.unpack_from(buf, body), strict=True))
        return Tick(
            security_id=sid,
            exchange_segment=seg,
            code=code,
            prev_close=v["prev_close"],
            prev_oi=v["prev_oi"],
        )

    if code is FeedCode.OI:
        (oi,) = _OI.unpack_from(buf, body)
        return Tick(security_id=sid, exchange_segment=seg, code=code, oi=oi)

    if code is FeedCode.QUOTE:
        v = dict(zip(_QUOTE_NAMES, _QUOTE.unpack_from(buf, body), strict=True))
        return Tick(
            security_id=sid,
            exchange_segment=seg,
            code=code,
            ltp=v["ltp"],
            last_trade_qty=v["ltq"],
            last_trade_time=_feed_time_to_ist(v["ltt"]),
            atp=v["atp"],
            volume=v["volume"],
            total_sell_qty=v["total_sell_qty"],
            total_buy_qty=v["total_buy_qty"],
            day_open=v["day_open"],
            day_close=v["day_close"],
            day_high=v["day_high"],
            day_low=v["day_low"],
        )

    if code is FeedCode.FULL:
        v = dict(zip(_FULL_NAMES, _FULL.unpack_from(buf, body), strict=True))
        depth_at = body + _FULL.size
        depth = tuple(
            DepthLevel(
                **dict(
                    zip(
                        _DEPTH_NAMES,
                        _DEPTH_LEVEL.unpack_from(buf, depth_at + i * _DEPTH_LEVEL.size),
                        strict=True,
                    )
                )
            )
            for i in range(DEPTH_LEVELS)
        )
        return Tick(
            security_id=sid,
            exchange_segment=seg,
            code=code,
            ltp=v["ltp"],
            last_trade_qty=v["ltq"],
            last_trade_time=_feed_time_to_ist(v["ltt"]),
            atp=v["atp"],
            volume=v["volume"],
            total_sell_qty=v["total_sell_qty"],
            total_buy_qty=v["total_buy_qty"],
            oi=v["oi"],
            oi_day_high=v["oi_day_high"],
            oi_day_low=v["oi_day_low"],
            day_open=v["day_open"],
            day_close=v["day_close"],
            day_high=v["day_high"],
            day_low=v["day_low"],
            depth=depth,
        )

    if code is FeedCode.DISCONNECT:
        (reason,) = _DISCONNECT.unpack_from(buf, body)
        return Tick(security_id=sid, exchange_segment=seg, code=code, disconnect_code=reason)

    raise DataError(f"unhandled feed code {code}", reason="ws_unhandled_code")


def decode_packets(buf: bytes) -> Iterator[Tick]:
    """Decode every packet in one WebSocket frame.

    A single frame carries multiple packets back to back, so framing is the
    thing to get right. Two independent checks, because mis-framing is silent:

      * the code must be one we know -- an unknown code means we have lost
        alignment, and continuing would decode garbage that looks like prices;
      * the declared ``message_length`` must equal the documented size for that
        code. The docs do not state whether the length includes the header, so
        both readings are accepted for the FIRST packet and the consistent one
        is then required for the rest of the frame. That turns an ambiguity in
        the documentation into an assertion against the wire.
    """
    offset = 0
    length_includes_header: bool | None = None

    while offset < len(buf):
        remaining = len(buf) - offset
        if remaining < HEADER_SIZE:
            raise DataError(
                f"trailing {remaining} bytes are too short for a header; frame mis-aligned",
                reason="ws_frame_misaligned",
            )

        header = decode_header(buf, offset)
        try:
            code = FeedCode(header.code)
        except ValueError as exc:
            raise DataError(
                f"unknown feed response code {header.code} at offset {offset}; "
                "the frame is mis-aligned and further decoding would be garbage",
                reason="ws_unknown_code",
            ) from exc

        expected = PACKET_SIZE[code]
        if length_includes_header is None:
            if header.message_length == expected:
                length_includes_header = True
            elif header.message_length == expected - HEADER_SIZE:
                length_includes_header = False
            else:
                raise DataError(
                    f"{code.name} declares message_length={header.message_length}, "
                    f"but the documented size is {expected} "
                    f"({expected - HEADER_SIZE} excluding the header)",
                    reason="ws_length_mismatch",
                )
        else:
            want = expected if length_includes_header else expected - HEADER_SIZE
            if header.message_length != want:
                raise DataError(
                    f"{code.name} declares message_length={header.message_length}, expected {want}",
                    reason="ws_length_mismatch",
                )

        if remaining < expected:
            raise DataError(
                f"{code.name} needs {expected} bytes, {remaining} remain; frame truncated",
                reason="ws_truncated_packet",
            )

        yield decode_packet(buf, offset, header)
        offset += expected


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------

REQUEST_SUBSCRIBE_TICKER = 15
REQUEST_SUBSCRIBE_QUOTE = 17
REQUEST_SUBSCRIBE_FULL = 21
REQUEST_DISCONNECT = 12

#: "You can only send upto 100 instruments in a single JSON message."
MAX_INSTRUMENTS_PER_MESSAGE = 100
#: "...upto five WebSocket connections per user with 5000 instruments on each."
MAX_INSTRUMENTS_PER_CONNECTION = 5000
MAX_CONNECTIONS_PER_USER = 5


def build_subscribe_messages(
    instruments: tuple[tuple[str, str], ...], *, request_code: int = REQUEST_SUBSCRIBE_QUOTE
) -> list[dict[str, object]]:
    """Chunk ``(exchange_segment, security_id)`` pairs into subscribe messages.

    Refuses rather than truncates above the per-connection cap. Silently
    dropping instrument 5001 means a leg that is never quoted, and the strategy
    would see a chain with a hole in it rather than an error.
    """
    if not instruments:
        raise DataError("no instruments to subscribe", reason="ws_no_instruments")
    if len(instruments) > MAX_INSTRUMENTS_PER_CONNECTION:
        raise DataError(
            f"{len(instruments)} instruments exceeds the {MAX_INSTRUMENTS_PER_CONNECTION} "
            "per-connection limit; open another connection",
            reason="ws_too_many_instruments",
        )

    messages: list[dict[str, object]] = []
    for start in range(0, len(instruments), MAX_INSTRUMENTS_PER_MESSAGE):
        chunk = instruments[start : start + MAX_INSTRUMENTS_PER_MESSAGE]
        messages.append(
            {
                "RequestCode": request_code,
                "InstrumentCount": len(chunk),
                "InstrumentList": [
                    {"ExchangeSegment": segment, "SecurityId": str(sec_id)}
                    for segment, sec_id in chunk
                ],
            }
        )
    return messages


def feed_url(token_reveal: str, client_id: str) -> str:
    """Build the feed URL.

    **The access token is a query parameter.** Dhan puts it in the URL rather
    than a header, so this string is a credential -- it must never be logged,
    printed, or put in an exception message. Use ``redacted_feed_url()``
    anywhere a human or a log will see it.
    """
    return f"wss://api-feed.dhan.co?version=2&token={token_reveal}&clientId={client_id}&authType=2"


def redacted_feed_url(client_id: str) -> str:
    """The same URL with the token removed. Safe for logs and errors."""
    return f"wss://api-feed.dhan.co?version=2&token=<redacted>&clientId={client_id}&authType=2"
