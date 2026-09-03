"""DhanHQ v2 binary feed protocol.

Every packet is built here with an INDEPENDENTLY written struct format -- typed
out from the documentation tables rather than imported from the module under
test -- and then decoded. If the decoder's layout and this second transcription
disagree, the round trip fails. That is a poor man's dual implementation, and it
is the only thing that catches a mistyped field: `int32` and `float32` are both
four bytes, so packet-size assertions pass while the value is garbage.

That bug was real (ATP typed `i` instead of `f` in QUOTE and FULL). These tests
exist because the size checks did not catch it.
"""

from __future__ import annotations

import struct

import pytest

from algoframework.core.clock import IST, ist_at
from algoframework.core.errors import DataError
from algoframework.data.sources.dhan_ws_protocol import (
    DEPTH_LEVELS,
    HEADER_SIZE,
    IST_OFFSET_SECONDS,
    MAX_INSTRUMENTS_PER_CONNECTION,
    MAX_INSTRUMENTS_PER_MESSAGE,
    PACKET_SIZE,
    REQUEST_SUBSCRIBE_QUOTE,
    FeedCode,
    build_subscribe_messages,
    decode_header,
    decode_packets,
    feed_url,
    redacted_feed_url,
)

SEC_ID = 46991
SEGMENT = 2
#: What the FEED sends for a 12:05 IST trade: IST wall-clock seconds labelled
#: as an epoch, i.e. the true epoch plus 05:30. See F-092.
LTT = int(ist_at(2026, 8, 27, 12, 5, 0).timestamp()) + IST_OFFSET_SECONDS


def header(code: int, msg_len: int) -> bytes:
    return struct.pack("<BhBi", code, msg_len, SEGMENT, SEC_ID)


# --- independently transcribed builders ----------------------------------


def ticker(ltp: float = 140.9, ltt: int = LTT, msg_len: int | None = None) -> bytes:
    body = struct.pack("<fi", ltp, ltt)
    return header(FeedCode.TICKER, msg_len if msg_len is not None else 16) + body


def quote(*, ltp: float = 140.9, atp: float = 149.75, volume: int = 27_392_950) -> bytes:
    body = struct.pack(
        "<fhifiiiffff",  # LTP LTQ LTT ATP VOL TSQ TBQ O C H L
        ltp,
        75,
        LTT,
        atp,
        volume,
        1000,
        900,
        130.0,
        0.0,
        152.0,
        128.0,
    )
    return header(FeedCode.QUOTE, 50) + body


def full(*, ltp: float = 140.9, atp: float = 149.75, oi: int = 5_194_410) -> bytes:
    body = struct.pack(
        "<fhifiiiiiiffff",  # ... plus OI, OI_HI, OI_LO before O C H L
        ltp,
        75,
        LTT,
        atp,
        27_392_950,
        1000,
        900,
        oi,
        5_300_000,
        700_000,
        130.0,
        0.0,
        152.0,
        128.0,
    )
    depth = b"".join(
        struct.pack("<iihhff", 325 + i, 585 + i, 3, 4, 140.9 - i * 0.05, 141.2 + i * 0.05)
        for i in range(DEPTH_LEVELS)
    )
    return header(FeedCode.FULL, 162) + body + depth


def oi_packet(oi: int = 5_194_410) -> bytes:
    return header(FeedCode.OI, 12) + struct.pack("<i", oi)


def prev_close(pc: float = 235.9, poi: int = 750_295) -> bytes:
    return header(FeedCode.PREV_CLOSE, 16) + struct.pack("<fi", pc, poi)


def disconnect(code: int = 805) -> bytes:
    return header(FeedCode.DISCONNECT, 10) + struct.pack("<h", code)


# --- header ---------------------------------------------------------------


def test_header_decodes_little_endian() -> None:
    h = decode_header(ticker())
    assert h.code == FeedCode.TICKER
    assert h.exchange_segment == SEGMENT
    # str, to match Instrument.security_id. FINDINGS.md F-088.
    assert h.security_id == "46991" and isinstance(h.security_id, str)


def test_short_buffer_refuses() -> None:
    with pytest.raises(DataError, match="too short"):
        decode_header(b"\x02\x00\x00")


# --- each packet type round-trips ----------------------------------------


def test_ticker_round_trip() -> None:
    (tick,) = list(decode_packets(ticker(ltp=140.9)))
    assert tick.code is FeedCode.TICKER
    assert tick.ltp == pytest.approx(140.9)
    assert tick.last_trade_time is not None
    assert tick.last_trade_time.tzinfo is IST
    assert tick.last_trade_time.strftime("%H:%M") == "12:05"


def test_quote_round_trip_including_atp_as_a_float() -> None:
    """The regression: ATP is float32, not int32.

    Both are 4 bytes, so a mistyped ATP shifts nothing and every other field
    still decodes correctly. Only the value is wrong, and only for this field.
    """
    (tick,) = list(decode_packets(quote(atp=149.75, ltp=140.9)))
    assert tick.atp == pytest.approx(149.75)
    assert tick.ltp == pytest.approx(140.9)
    assert tick.volume == 27_392_950
    assert tick.day_high == pytest.approx(152.0)
    assert tick.day_low == pytest.approx(128.0)
    assert tick.last_trade_qty == 75


def test_full_round_trip_with_depth() -> None:
    (tick,) = list(decode_packets(full(oi=5_194_410, atp=149.75)))
    assert tick.atp == pytest.approx(149.75)
    assert tick.oi == 5_194_410
    assert tick.oi_day_high == 5_300_000
    assert len(tick.depth) == DEPTH_LEVELS
    best = tick.best_bid
    assert best is not None
    assert best.bid_qty == 325 and best.ask_qty == 585
    assert best.bid_price == pytest.approx(140.9)
    assert best.ask_price == pytest.approx(141.2)
    # depth must be ordered best-first
    assert tick.depth[0].bid_price > tick.depth[-1].bid_price


def test_oi_packet_round_trip() -> None:
    (tick,) = list(decode_packets(oi_packet(5_194_410)))
    assert tick.oi == 5_194_410 and tick.ltp is None


def test_prev_close_round_trip() -> None:
    (tick,) = list(decode_packets(prev_close(235.9, 750_295)))
    assert tick.prev_close == pytest.approx(235.9)
    assert tick.prev_oi == 750_295


def test_disconnect_packet_carries_its_reason() -> None:
    (tick,) = list(decode_packets(disconnect(805)))
    assert tick.code is FeedCode.DISCONNECT
    assert tick.disconnect_code == 805


# --- framing: several packets per WS frame -------------------------------


def test_multiple_packets_in_one_frame() -> None:
    """A frame carries packets back to back. Mis-framing is silent, so this is
    the single most important decoding property."""
    frame = ticker() + quote() + oi_packet() + prev_close() + full()
    ticks = list(decode_packets(frame))
    assert [t.code for t in ticks] == [
        FeedCode.TICKER,
        FeedCode.QUOTE,
        FeedCode.OI,
        FeedCode.PREV_CLOSE,
        FeedCode.FULL,
    ]
    assert sum(PACKET_SIZE[t.code] for t in ticks) == len(frame)


def test_unknown_code_halts_rather_than_decoding_garbage() -> None:
    """Losing alignment must fail loudly. Continuing would emit plausible prices."""
    frame = ticker() + header(99, 16) + b"\x00" * 8
    with pytest.raises(DataError, match="unknown feed response code"):
        list(decode_packets(frame))


def test_truncated_final_packet_refuses() -> None:
    frame = ticker() + quote()[:20]
    with pytest.raises(DataError, match=r"truncated|mis-aligned"):
        list(decode_packets(frame))


def test_trailing_bytes_refuse() -> None:
    with pytest.raises(DataError, match="mis-aligned"):
        list(decode_packets(ticker() + b"\x01\x02"))


def test_declared_length_is_validated_against_the_documented_size() -> None:
    """The docs never say whether message_length includes the header.

    Both readings are accepted for the first packet; the frame must then be
    consistent. A packet whose length matches NEITHER is a transcription error
    and must surface immediately.
    """
    with pytest.raises(DataError, match="documented size"):
        list(decode_packets(ticker(msg_len=999)))


def test_a_frame_may_declare_lengths_excluding_the_header() -> None:
    frame = ticker(msg_len=16 - HEADER_SIZE) + ticker(msg_len=16 - HEADER_SIZE)
    assert len(list(decode_packets(frame))) == 2


def test_a_frame_may_not_mix_both_length_conventions() -> None:
    frame = ticker(msg_len=16) + ticker(msg_len=8)
    with pytest.raises(DataError, match="expected"):
        list(decode_packets(frame))


# --- last trade time ------------------------------------------------------


def test_feed_timestamps_are_ist_shifted_not_unix_epoch() -> None:
    """FINDINGS.md F-092, pinned to a value observed on the LIVE feed.

    At 14:57:14 IST on 2026-08-27 the feed carried 1787842634. Read as a Unix
    epoch that is 20:27:14 IST -- 5.5 hours in the FUTURE. Nothing raises on a
    future timestamp: the staleness gate computes a negative age and passes
    everything forever.

    The charts REST endpoint uses a genuine epoch (F-087). Same broker, same
    word "EPOCH" in both docs, two different conventions.
    """
    observed_raw = 1787842634
    observed_wall_clock = "2026-08-27 14:57:14"

    (tick,) = list(decode_packets(ticker(ltt=observed_raw)))
    assert tick.last_trade_time is not None
    assert tick.last_trade_time.strftime("%Y-%m-%d %H:%M:%S") == observed_wall_clock
    assert tick.last_trade_time.tzinfo is IST

    # And the naive reading, so the test documents what it is preventing.
    from datetime import datetime as _dt

    naive = _dt.fromtimestamp(observed_raw, tz=IST)
    assert (naive - tick.last_trade_time).total_seconds() == IST_OFFSET_SECONDS


def test_a_feed_timestamp_never_lands_in_the_future() -> None:
    """The property that would have caught F-092 without knowing the cause."""
    now_ist = ist_at(2026, 8, 27, 14, 57, 14)
    raw = int(now_ist.timestamp()) + IST_OFFSET_SECONDS  # what the feed sends
    (tick,) = list(decode_packets(ticker(ltt=raw)))
    assert tick.last_trade_time is not None
    assert tick.last_trade_time <= now_ist


def test_zero_last_trade_time_is_none_not_1970() -> None:
    """ "No trade yet today" must not become an epoch-zero timestamp -- that
    would make the staleness gate see every quote as infinitely old."""
    (tick,) = list(decode_packets(ticker(ltt=0)))
    assert tick.last_trade_time is None


# --- subscribe messages ---------------------------------------------------


def test_subscribe_chunks_at_one_hundred_instruments() -> None:
    instruments = tuple(("NSE_FNO", str(i)) for i in range(250))
    messages = build_subscribe_messages(instruments)
    assert [m["InstrumentCount"] for m in messages] == [100, 100, 50]
    assert all(m["RequestCode"] == REQUEST_SUBSCRIBE_QUOTE for m in messages)
    assert len(messages[0]["InstrumentList"]) == MAX_INSTRUMENTS_PER_MESSAGE  # type: ignore[arg-type]


def test_exceeding_the_connection_limit_refuses_rather_than_truncates() -> None:
    """A silently dropped instrument is a leg that is never quoted, and the
    strategy sees a chain with a hole in it instead of an error."""
    too_many = tuple(("NSE_FNO", str(i)) for i in range(MAX_INSTRUMENTS_PER_CONNECTION + 1))
    with pytest.raises(DataError, match="per-connection limit"):
        build_subscribe_messages(too_many)


def test_empty_subscription_refuses() -> None:
    with pytest.raises(DataError, match="no instruments"):
        build_subscribe_messages(())


def test_security_ids_are_stringified_in_the_request() -> None:
    messages = build_subscribe_messages((("NSE_FNO", "46991"),))
    entry = messages[0]["InstrumentList"][0]  # type: ignore[index]
    assert entry == {"ExchangeSegment": "NSE_FNO", "SecurityId": "46991"}


# --- the token is in the URL ---------------------------------------------


def test_feed_url_contains_the_token_and_the_redacted_one_does_not() -> None:
    """Dhan puts the access token in a QUERY PARAMETER, so the URL is itself a
    credential. GUARDRAILS.md section 2 rule 8 -- it must never reach a log."""
    secret = "eyJhbGciOi.PAYLOAD.sig"
    assert secret in feed_url(secret, "1109345479")
    safe = redacted_feed_url("1109345479")
    assert secret not in safe
    assert "<redacted>" in safe
    assert "1109345479" in safe  # client id is still useful for support
