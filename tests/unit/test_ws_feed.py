"""Feed reconnect, resubscribe and gap accounting.

PLAN.md Phase 1 acceptance:
  "Deliberate socket kill -> reconnect within 5s, resubscribe verified,
   **gap recorded in the log**"

Driven by a fake socket, because the interesting behaviour only happens when
things go wrong and you cannot ask an exchange to drop your connection on cue.
Injecting the connection is what makes "kill the socket mid-frame" a one-line
test instead of an integration ritual.
"""

from __future__ import annotations

import json
import random
import struct
from collections.abc import Callable
from datetime import timedelta

import pytest

from algoframework.core.clock import SimClock, ist_at
from algoframework.core.errors import DataError
from algoframework.data.sources.dhan_ws import (
    MAX_BACKOFF,
    DhanFeed,
    WebSocketLike,
    instruments_for_chain,
)
from algoframework.data.sources.dhan_ws_protocol import FeedCode

T0 = ist_at(2026, 8, 27, 11, 4, 0)


def advancing(clock: SimClock) -> Callable[[float], None]:
    """A `sleep` that moves the simulated clock instead of blocking.

    Injecting sleep is what makes backoff testable without real time passing --
    a reconnect test that actually waits five seconds is a test nobody runs.
    """

    def _sleep(seconds: float) -> None:
        clock.advance(timedelta(seconds=seconds))

    return _sleep


INSTRUMENTS = (("NSE_FNO", "46991"), ("NSE_FNO", "46992"))


def ticker(sec_id: int = 46991, ltp: float = 140.9) -> bytes:
    return struct.pack("<BhBi", FeedCode.TICKER, 16, 2, sec_id) + struct.pack("<fi", ltp, 0)


def disconnect(code: int = 805) -> bytes:
    return struct.pack("<BhBi", FeedCode.DISCONNECT, 10, 2, 0) + struct.pack("<h", code)


class FakeSocket:
    """A socket that yields a scripted sequence and can die on cue."""

    def __init__(self, script: list[object]) -> None:
        self.script = list(script)
        self.sent: list[str] = []
        self.closed = False

    def send(self, message: str) -> None:
        self.sent.append(message)

    def recv(self) -> bytes | str:
        if not self.script:
            raise OSError("socket exhausted")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item  # type: ignore[return-value]

    def close(self) -> None:
        self.closed = True

    def subscriptions(self) -> list[dict[str, object]]:
        return [json.loads(m) for m in self.sent]


def make_feed(
    scripts: list[list[object]], *, clock: SimClock | None = None
) -> tuple[DhanFeed, list[FakeSocket]]:
    sockets: list[FakeSocket] = []

    def connect() -> FakeSocket:
        if not scripts:
            raise OSError("no more sockets")
        sock = FakeSocket(scripts.pop(0))
        sockets.append(sock)
        return sock

    feed = DhanFeed(
        connect,
        client_id="1109345479",
        clock=clock or SimClock(T0),
        instruments=INSTRUMENTS,
        rng=random.Random(7),  # deterministic jitter
    )
    return feed, sockets


# --- subscription ---------------------------------------------------------


def test_subscribe_is_sent_on_connect() -> None:
    feed, sockets = make_feed([[ticker()]])
    feed.connect()
    msg = sockets[0].subscriptions()[0]
    assert msg["InstrumentCount"] == 2
    assert msg["InstrumentList"][0] == {"ExchangeSegment": "NSE_FNO", "SecurityId": "46991"}  # type: ignore[index]


def test_resubscribe_sends_the_FULL_list_after_a_drop() -> None:
    """PLAN.md: "resubscribe verified".

    A reconnect is a fresh server-side session with no memory of what we
    wanted. A partial resubscribe leaves exactly the legs you are trading
    unquoted, and nothing reports it.
    """
    feed, sockets = make_feed([[ticker(), OSError("killed")], [ticker(), ticker()]])
    ticks = feed.ticks(sleep=lambda _s: None)
    for _ in range(3):
        next(ticks)

    assert len(sockets) == 2, "expected a reconnect"
    first, second = sockets[0].subscriptions(), sockets[1].subscriptions()
    assert first == second, "resubscription must repeat the complete instrument list"
    assert second[0]["InstrumentCount"] == 2


# --- gap accounting -------------------------------------------------------


def test_a_socket_kill_records_a_gap() -> None:
    """The acceptance criterion's real subject.

    Ticks between the drop and the resubscribe are simply gone. A 5m bar
    spanning that window is built from partial data, and this record is the
    only way anything downstream can know.
    """
    clock = SimClock(T0)
    feed, _ = make_feed([[ticker(), OSError("killed")], [ticker()]], clock=clock)
    ticks = feed.ticks(sleep=advancing(clock))

    next(ticks)  # first tick, socket healthy
    clock.advance(timedelta(seconds=3))
    next(ticks)  # forces the drop, reconnect, next tick

    assert feed.stats.reconnects == 1
    assert len(feed.stats.gaps) == 1
    gap = feed.stats.gaps[0]
    assert gap.duration > timedelta(0)
    assert gap.reconnect_attempts >= 1
    assert feed.stats.total_gap == gap.duration


def test_a_gap_can_be_tested_against_a_bar_window() -> None:
    """What the record is FOR: flagging bars built through the outage."""
    clock = SimClock(T0)
    feed, _ = make_feed([[ticker(), OSError("x")], [ticker()]], clock=clock)
    ticks = feed.ticks(sleep=advancing(clock))
    next(ticks)
    clock.advance(timedelta(seconds=2))
    next(ticks)

    gap = feed.stats.gaps[0]
    bar_start, bar_end = T0, T0 + timedelta(minutes=5)
    assert gap.overlaps(bar_start, bar_end)
    assert not gap.overlaps(bar_end, bar_end + timedelta(minutes=5))


def test_server_disconnect_packet_is_treated_as_a_drop() -> None:
    """Code 805 = a sixth connection stole ours. That is a gap, not a shrug."""
    clock = SimClock(T0)
    feed, sockets = make_feed([[ticker(), disconnect(805)], [ticker()]], clock=clock)
    ticks = feed.ticks(sleep=advancing(clock))

    assert next(ticks).code is FeedCode.TICKER
    bye = next(ticks)
    assert bye.code is FeedCode.DISCONNECT and bye.disconnect_code == 805
    next(ticks)  # reconnects
    assert len(sockets) == 2
    assert feed.stats.reconnects == 1


# --- backoff --------------------------------------------------------------


def test_backoff_is_bounded_and_jittered() -> None:
    """GUARDRAILS.md section 2 rule 12: bounded, with jitter."""
    feed, _ = make_feed([[ticker()]])
    delays = [feed._backoff(i).total_seconds() for i in range(12)]
    assert all(d <= MAX_BACKOFF.total_seconds() for d in delays)
    assert delays[0] < delays[5]  # it grows
    assert len({round(d, 6) for d in delays[8:]}) > 1  # ...and is jittered at the cap


def test_reconnect_lands_within_five_seconds() -> None:
    """PLAN.md acceptance: "reconnect within 5s"."""
    feed, _ = make_feed([[ticker()]])
    assert max(feed._backoff(i) for i in range(20)) <= MAX_BACKOFF


def test_reconnect_attempts_are_bounded() -> None:
    """An unbounded retry loop is how a bad morning becomes a reject storm."""
    clock = SimClock(T0)

    def always_fails() -> object:
        raise OSError("refused")

    feed = DhanFeed(
        always_fails,  # type: ignore[arg-type]
        client_id="1109345479",
        clock=clock,
        instruments=INSTRUMENTS,
        max_reconnects=3,
    )
    with pytest.raises(DataError, match=r"reconnect_exhausted|giving up"):
        list(feed.ticks(sleep=lambda _s: None))


def test_the_exhaustion_error_does_not_leak_the_token() -> None:
    """The feed URL carries the access token as a QUERY PARAMETER."""
    clock = SimClock(T0)

    def always_fails() -> object:
        raise OSError("refused")

    feed = DhanFeed(
        always_fails,  # type: ignore[arg-type]
        client_id="1109345479",
        clock=clock,
        instruments=INSTRUMENTS,
        max_reconnects=1,
    )
    try:
        list(feed.ticks(sleep=lambda _s: None))
    except DataError as exc:
        assert "<redacted>" in str(exc)
        assert "token=eyJ" not in str(exc)


# --- silence detection ----------------------------------------------------


def test_silence_beyond_the_server_timeout_is_detected() -> None:
    """A socket can be open and dead. The server closes after 40s of silence."""
    clock = SimClock(T0)
    feed, _ = make_feed([[ticker(), ticker()]], clock=clock)
    ticks = feed.ticks(sleep=lambda _s: None)
    next(ticks)

    assert not feed.is_silent()
    clock.advance(timedelta(seconds=41))
    assert feed.is_silent()


def test_no_ticks_yet_is_not_silence() -> None:
    """Before the first tick there is nothing to be silent about."""
    feed, _ = make_feed([[ticker()]])
    assert not feed.is_silent()


# --- decode errors halt, they do not reconnect ---------------------------


def test_a_decode_error_halts_rather_than_reconnecting() -> None:
    """Malformed frames mean our layout is wrong, or the stream is corrupt.

    Reconnecting would re-read the same bytes forever. GUARDRAILS.md section 2
    rule 6: an unhandled error must halt orders, not be swallowed.
    """
    bad = struct.pack("<BhBi", 99, 16, 2, 46991) + b"\x00" * 8
    feed, _ = make_feed([[bad]])
    with pytest.raises(DataError, match="unknown feed response code"):
        list(feed.ticks(sleep=lambda _s: None))


def test_a_text_frame_is_surfaced_not_discarded() -> None:
    feed, _ = make_feed([["some server message"]])
    with pytest.raises(DataError, match="text frame"):
        list(feed.ticks(sleep=lambda _s: None))


# --- helpers --------------------------------------------------------------


def test_instruments_for_chain_builds_pairs() -> None:
    assert instruments_for_chain(("46991", "46992")) == (
        ("NSE_FNO", "46991"),
        ("NSE_FNO", "46992"),
    )


def test_the_adapter_translates_library_exceptions_to_oserror() -> None:
    """The whole reason the adapter exists.

    `websockets` raises WebSocketException, which does NOT inherit from
    OSError. The feed catches (OSError, RuntimeError) deliberately --
    GUARDRAILS.md section 2 rule 6 forbids catching broad Exception and
    continuing. Without translation the state machine would have to widen its
    catch (swallowing genuine bugs) or import the library (defeating the
    separation).
    """
    from websockets.exceptions import ConnectionClosedError, WebSocketException

    from algoframework.data.sources.dhan_ws import _WebSocketsAdapter

    assert not issubclass(WebSocketException, OSError), (
        "if this ever becomes true the adapter's translation is redundant"
    )

    class Dying:
        def send(self, _m: str) -> None:
            raise ConnectionClosedError(None, None)

        def recv(self) -> bytes:
            raise ConnectionClosedError(None, None)

        def close(self) -> None:
            raise ConnectionClosedError(None, None)

    adapter = _WebSocketsAdapter(Dying())
    with pytest.raises(OSError, match="send failed"):
        adapter.send("x")
    with pytest.raises(OSError, match="recv failed"):
        adapter.recv()
    adapter.close()  # close swallows: a failed goodbye is not an error


def test_a_dying_real_adapter_drives_the_reconnect_path() -> None:
    """End to end: library exception -> OSError -> gap recorded -> resubscribe."""
    from websockets.exceptions import ConnectionClosedError

    from algoframework.data.sources.dhan_ws import _WebSocketsAdapter

    clock = SimClock(T0)
    frames: list[list[object]] = [
        [ticker(), ConnectionClosedError(None, None)],
        [ticker()],
    ]
    made: list[FakeSocket] = []

    def connect() -> WebSocketLike:
        sock = FakeSocket(frames.pop(0))
        made.append(sock)
        return _WebSocketsAdapter(sock)

    feed = DhanFeed(
        connect,
        client_id="1109345479",
        clock=clock,
        instruments=INSTRUMENTS,
        rng=random.Random(1),
    )
    ticks = feed.ticks(sleep=advancing(clock))
    next(ticks)
    clock.advance(timedelta(seconds=2))
    next(ticks)

    assert feed.stats.reconnects == 1
    assert len(feed.stats.gaps) == 1
    assert made[0].subscriptions() == made[1].subscriptions()
