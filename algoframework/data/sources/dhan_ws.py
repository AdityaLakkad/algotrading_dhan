"""DhanHQ v2 live market feed -- transport, reconnect and gap accounting.

PLAN.md Phase 1 task 2. Binary decoding lives in `dhan_ws_protocol.py`; this
module is sockets, retries and bookkeeping.

**The connection is injected.** `DhanFeed` takes a factory that returns
something with `send` / `recv` / `close`, so the whole reconnect-and-gap state
machine is testable against a fake socket -- no library, no token, no open
market. That matters because the interesting behaviour here only happens when
things go wrong, and you cannot ask a real exchange to drop your socket on cue.

**Gaps are recorded, never smoothed.** When the socket dies at 11:04:12 and
resubscribes at 11:04:15, three seconds of ticks are simply gone. The bars
spanning that window are built from partial data, and nothing downstream can
tell unless we say so. PLAN.md Phase 1 requires the gap in the log; the reason
is that a bar silently built from half its ticks is a fabricated number wearing
a real one's clothes.
"""

from __future__ import annotations

import contextlib
import json
import random
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect as ws_connect

from algoframework.core.clock import Clock
from algoframework.core.errors import DataError
from algoframework.data.sources.dhan_ws_protocol import (
    REQUEST_DISCONNECT,
    REQUEST_SUBSCRIBE_QUOTE,
    FeedCode,
    Tick,
    build_subscribe_messages,
    decode_packets,
    feed_url,
    redacted_feed_url,
)

#: PLAN.md Phase 1 acceptance: "reconnect within 5s". Bounded, with jitter, per
#: GUARDRAILS.md section 2 rule 12 -- an unbounded retry loop is a reject storm.
INITIAL_BACKOFF = timedelta(milliseconds=250)
MAX_BACKOFF = timedelta(seconds=5)
BACKOFF_FACTOR = 2.0

#: Server pings every 10s and closes after 40s of silence. If we have heard
#: nothing for this long, the connection is dead even if the socket says open.
SILENCE_TIMEOUT = timedelta(seconds=40)

#: How long a single ``recv()`` may block before it is treated as a drop. The
#: server pings every 10s and closes after 40s of silence, so a live FULL
#: subscription that has gone this long without a frame is a connection that has
#: stopped delivering -- and a ``recv()`` with no timeout would block on it
#: forever, which is how a silent feed hangs the whole session (F-108).
RECV_TIMEOUT = 35.0


class WebSocketLike(Protocol):
    """The slice of a WebSocket client this module needs.

    Deliberately four methods. Narrow enough that a fake is three lines and a
    real adapter is a thin wrapper, which is what keeps the library choice from
    leaking into the state machine.
    """

    def send(self, message: str) -> None: ...
    def recv(self) -> bytes | str: ...
    def close(self) -> None: ...


ConnectFactory = Callable[[], WebSocketLike]


@dataclass(frozen=True, slots=True)
class FeedGap:
    """A window during which ticks were not being received.

    Persisted and logged. This is evidence, not diagnostics: a 5m bar
    overlapping a gap was built from partial data, and six months later this
    record is the only way to know that.
    """

    started_at: datetime
    ended_at: datetime
    reason: str
    reconnect_attempts: int

    @property
    def duration(self) -> timedelta:
        return self.ended_at - self.started_at

    def overlaps(self, start: datetime, end: datetime) -> bool:
        """Did this gap touch the window [start, end)? Used to flag bars."""
        return self.started_at < end and start < self.ended_at


@dataclass
class FeedStats:
    connects: int = 0
    reconnects: int = 0
    packets_decoded: int = 0
    decode_errors: int = 0
    gaps: list[FeedGap] = field(default_factory=list)

    @property
    def total_gap(self) -> timedelta:
        return sum((g.duration for g in self.gaps), timedelta())


class DhanFeed:
    """Subscribes to instruments and yields decoded ticks, reconnecting as needed."""

    name = "dhan_ws"

    def __init__(
        self,
        connect: ConnectFactory,
        *,
        client_id: str,
        clock: Clock,
        instruments: tuple[tuple[str, str], ...] = (),
        request_code: int = REQUEST_SUBSCRIBE_QUOTE,
        max_reconnects: int = 20,
        rng: random.Random | None = None,
    ) -> None:
        self._connect = connect
        self._client_id = client_id
        self._clock = clock
        self._instruments = instruments
        self._request_code = request_code
        self._max_reconnects = max_reconnects
        self._rng = rng or random.Random()

        self._ws: WebSocketLike | None = None
        self._last_tick_at: datetime | None = None
        self._disconnected_at: datetime | None = None
        self.stats = FeedStats()

    # -- lifecycle ---------------------------------------------------------

    def connect(self) -> None:
        """Open the socket and subscribe. Safe to call again after a drop."""
        self._ws = self._connect()
        self.stats.connects += 1
        self._subscribe()

    def _subscribe(self) -> None:
        """(Re)send the full subscription.

        Always the COMPLETE list, never a delta. A reconnect gives us a fresh
        server-side session with no memory of what we wanted, and a partial
        resubscribe is how you end up with a chain that is quoted except for
        the two legs you are actually trading.
        """
        if self._ws is None:
            raise DataError("cannot subscribe before connecting", reason="ws_not_connected")
        if not self._instruments:
            return
        for message in build_subscribe_messages(self._instruments, request_code=self._request_code):
            self._ws.send(json.dumps(message))

    def subscribe(self, instruments: tuple[tuple[str, str], ...]) -> None:
        self._instruments = instruments
        if self._ws is not None:
            self._subscribe()

    def close(self) -> None:
        if self._ws is None:
            return
        # The socket may already be gone; there is then nothing to tell the
        # server, and failing to say goodbye is not an error worth raising.
        with contextlib.suppress(OSError, RuntimeError):
            self._ws.send(json.dumps({"RequestCode": REQUEST_DISCONNECT}))
        try:
            self._ws.close()
        finally:
            self._ws = None

    # -- reading -----------------------------------------------------------

    def last_tick_at(self) -> datetime | None:
        return self._last_tick_at

    def is_silent(self, *, timeout: timedelta = SILENCE_TIMEOUT) -> bool:
        """Have we heard nothing for longer than the server's own timeout?

        A socket can be open and dead. The server pings every 10s and closes
        after 40s of silence, so silence past that is a connection that has
        stopped delivering, whatever the file descriptor says.
        """
        if self._last_tick_at is None:
            return False
        return self._clock.now() - self._last_tick_at > timeout

    def _backoff(self, attempt: int) -> timedelta:
        """Exponential, capped, with jitter.

        Jitter matters even for one client: without it, a reconnect that fails
        retries on exactly the same schedule every time, which turns a
        transient server-side problem into a synchronised hammer.
        """
        base = min(
            INITIAL_BACKOFF.total_seconds() * (BACKOFF_FACTOR**attempt),
            MAX_BACKOFF.total_seconds(),
        )
        return timedelta(seconds=base * (0.5 + self._rng.random() * 0.5))

    def _record_gap(self, reason: str, attempts: int) -> FeedGap:
        started = self._disconnected_at or self._last_tick_at or self._clock.now()
        gap = FeedGap(
            started_at=started,
            ended_at=self._clock.now(),
            reason=reason,
            reconnect_attempts=attempts,
        )
        self.stats.gaps.append(gap)
        self._disconnected_at = None
        return gap

    def ticks(self, *, sleep: Callable[[float], None] | None = None) -> Iterator[Tick]:
        """Yield decoded ticks forever, reconnecting on failure.

        ``sleep`` is injected so backoff is testable without real time passing.

        A decode error does NOT reconnect: it means the frame was malformed or
        our layout is wrong, and reconnecting would just re-read the same
        stream. It is counted, surfaced, and re-raised -- an unhandled decode
        error must halt, not be swallowed (GUARDRAILS.md section 2 rule 6).
        """
        pause = sleep or (lambda _seconds: None)
        attempts = 0

        while True:
            if self._ws is None:
                if attempts > self._max_reconnects:
                    raise DataError(
                        f"giving up after {attempts} reconnect attempts to "
                        f"{redacted_feed_url(self._client_id)}",
                        reason="ws_reconnect_exhausted",
                    )
                if attempts:
                    pause(self._backoff(attempts).total_seconds())
                try:
                    self.connect()
                except (OSError, RuntimeError) as exc:
                    attempts += 1
                    self._disconnected_at = self._disconnected_at or self._clock.now()
                    del exc
                    continue

                if attempts:
                    self.stats.reconnects += 1
                    self._record_gap("reconnected", attempts)
                attempts = 0

            assert self._ws is not None
            try:
                frame = self._ws.recv()
            except (OSError, RuntimeError):
                self._disconnected_at = self._clock.now()
                self._ws = None
                attempts += 1
                continue

            if isinstance(frame, str):
                # The feed is binary. A text frame is a server-side message,
                # not market data; surfacing it beats silently discarding it.
                raise DataError(
                    f"unexpected text frame from the feed: {frame[:200]}",
                    reason="ws_text_frame",
                )

            for tick in decode_packets(frame):
                self.stats.packets_decoded += 1
                if tick.code is FeedCode.DISCONNECT:
                    # The server is closing us. Treat it as a drop so the gap
                    # is recorded and the reconnect path runs.
                    self._disconnected_at = self._clock.now()
                    self._ws = None
                    attempts += 1
                    yield tick
                    break
                self._last_tick_at = self._clock.now()
                yield tick


class _WebSocketsAdapter:
    """Wraps `websockets` sync client to the narrow WebSocketLike protocol.

    **This is the only place the library appears.** Two jobs:

    1. Narrow the surface to send/recv/close, so swapping the library later
       touches this class and nothing else.
    2. **Translate exceptions.** `websockets` raises `WebSocketException`, which
       inherits from `Exception` -- not from `OSError`. The feed's reconnect
       logic catches `(OSError, RuntimeError)` deliberately, because
       GUARDRAILS.md section 2 rule 6 forbids catching broad `Exception` and
       continuing. Without this translation the state machine would either have
       to widen its catch (swallowing genuine bugs) or import the library
       (defeating the separation). Translating at the boundary keeps both
       properties.
    """

    __slots__ = ("_cm", "_recv_timeout", "_ws")

    def __init__(self, ws: Any, cm: Any = None, *, recv_timeout: float | None = None) -> None:
        self._ws = ws
        self._recv_timeout = recv_timeout
        # websockets >= 17 expects connect() to be used as a context manager.
        # This adapter holds the connection across many recv() calls, so the
        # manager is entered explicitly at construction and exited on close --
        # the same lifecycle, spelled out rather than borrowed from a `with`.
        self._cm = cm

    def send(self, message: str) -> None:
        try:
            self._ws.send(message)
        except WebSocketException as exc:
            raise OSError(f"feed send failed: {type(exc).__name__}") from exc

    def recv(self) -> bytes | str:
        try:
            frame: bytes | str = (
                self._ws.recv(timeout=self._recv_timeout)
                if self._recv_timeout is not None
                else self._ws.recv()
            )
        except WebSocketException as exc:
            raise OSError(f"feed recv failed: {type(exc).__name__}") from exc
        except TimeoutError as exc:
            # A live feed that has gone RECV_TIMEOUT without a frame is dead;
            # surface it as a drop so `ticks()` runs its bounded reconnect path
            # instead of blocking here forever.
            raise OSError("feed recv timed out") from exc
        return frame

    def close(self) -> None:
        with contextlib.suppress(WebSocketException, OSError):
            self._ws.close()
        if self._cm is not None:
            with contextlib.suppress(Exception):
                self._cm.__exit__(None, None, None)


def make_connect_factory(
    token_reveal: str,
    client_id: str,
    *,
    open_timeout: float = 10.0,
    close_timeout: float = 5.0,
    recv_timeout: float = RECV_TIMEOUT,
) -> ConnectFactory:
    """Build a real connection factory against the Dhan feed.

    Note `max_size=None`: a Full-packet frame for a large subscription can
    exceed the library's 1 MiB default, and the library's response to an
    oversized frame is to close the connection -- which would present as a
    mysterious periodic disconnect under exactly the conditions (many
    instruments, busy market) where the feed matters most.

    The URL carries the access token as a query parameter, so it is a
    credential. It is built here, passed straight to `connect`, and never
    logged; every error path uses `redacted_feed_url`.
    """

    def connect() -> WebSocketLike:
        url = feed_url(token_reveal, client_id)
        try:
            cm = ws_connect(
                url,
                open_timeout=open_timeout,
                close_timeout=close_timeout,
                max_size=None,
            )
            ws = cm.__enter__()
        except WebSocketException as exc:
            raise OSError(
                f"could not open {redacted_feed_url(client_id)}: {type(exc).__name__}"
            ) from exc
        return _WebSocketsAdapter(ws, cm, recv_timeout=recv_timeout)

    return connect


def instruments_for_chain(
    security_ids: tuple[str, ...], *, segment: str = "NSE_FNO"
) -> tuple[tuple[str, str], ...]:
    """Turn resolved security ids into subscription pairs."""
    return tuple((segment, sid) for sid in security_ids)
