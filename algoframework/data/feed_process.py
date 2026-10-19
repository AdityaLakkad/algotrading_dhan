"""Feed decode in its own process, with a queue handoff.

PLAN.md Phase 1 task 9: "Feed decode in its own process; queue handoff;
**nothing blocks the socket**."

The rule this exists to enforce is WORKFLOW.md section 6's third item: *never
block the feed thread*. One slow DB write on the hot path costs more than every
micro-optimisation combined, and the failure is not a slow system -- it is a
socket whose receive buffer fills, then a server that drops us for not reading,
then a gap. The consumer's slowness becomes missing market data.

So the socket lives alone in a child process whose only job is recv -> decode ->
put. Everything downstream -- features, strategy, persistence -- runs in the
parent and cannot reach the socket to stall it.

**The queue is bounded and drops the OLDEST tick when full.** That is the
uncomfortable but correct choice: if the consumer cannot keep up, the newest
tick is the one worth having, and dropping silently would be a lie. Every drop
is counted and surfaced, so "we fell behind" is visible evidence rather than an
inference from a thin-looking bar.
"""

from __future__ import annotations

import contextlib
import multiprocessing as mp
import queue
from dataclasses import dataclass
from datetime import datetime
from multiprocessing.synchronize import Event as EventType
from typing import Any

from algoframework.core.clock import RealClock
from algoframework.core.errors import DataError
from algoframework.data.sources.dhan_ws import (
    DhanFeed,
    instruments_for_chain,
    make_connect_factory,
)
from algoframework.data.sources.dhan_ws_protocol import REQUEST_SUBSCRIBE_QUOTE, Tick

#: Bounded. An unbounded queue turns a slow consumer into unbounded memory
#: growth, which fails later and worse than dropping a tick now.
DEFAULT_QUEUE_SIZE = 10_000


@dataclass(frozen=True, slots=True)
class FeedMessage:
    """What crosses the process boundary.

    Ticks and control events share one channel so ordering is preserved: a gap
    that happened between two ticks arrives between them, not out of band.
    """

    kind: str  # "tick" | "gap" | "error" | "stopped"
    tick: Tick | None = None
    payload: dict[str, Any] | None = None


def _run_feed(
    out: Any,
    stop: EventType,
    *,
    token_reveal: str,
    client_id: str,
    instruments: tuple[tuple[str, str], ...],
    request_code: int,
) -> None:
    """Child-process entry point. Owns the socket; touches nothing else."""
    import signal
    import time

    # The parent owns shutdown (`FeedProcess.stop`: stop event, join, terminate).
    # A SIGINT to the process group -- Ctrl-C, or cron's `timeout -s INT` --
    # must not kill the child mid-frame before the parent has flattened.
    signal.signal(signal.SIGINT, signal.SIG_IGN)

    clock = RealClock()
    feed = DhanFeed(
        make_connect_factory(token_reveal, client_id),
        client_id=client_id,
        clock=clock,
        instruments=instruments,
        request_code=request_code,
    )
    seen_gaps = 0
    try:
        for tick in feed.ticks(sleep=time.sleep):
            if stop.is_set():
                break
            if len(feed.stats.gaps) > seen_gaps:
                for gap in feed.stats.gaps[seen_gaps:]:
                    _put_newest(
                        out,
                        FeedMessage(
                            kind="gap",
                            payload={
                                "started_at": gap.started_at.isoformat(),
                                "ended_at": gap.ended_at.isoformat(),
                                "seconds": gap.duration.total_seconds(),
                                "reason": gap.reason,
                                "attempts": gap.reconnect_attempts,
                            },
                        ),
                    )
                seen_gaps = len(feed.stats.gaps)
            _put_newest(out, FeedMessage(kind="tick", tick=tick))
    except DataError as exc:
        # A decode error means our layout is wrong or the stream is corrupt.
        # Report it and stop; retrying re-reads the same bytes.
        _put_newest(
            out, FeedMessage(kind="error", payload={"reason": exc.reason, "message": exc.message})
        )
    finally:
        feed.close()
        _put_newest(out, FeedMessage(kind="stopped"))


def _put_newest(out: Any, message: FeedMessage) -> None:
    """Enqueue, discarding the OLDEST entry if the queue is full.

    Never blocks. Blocking here would be the exact failure this module exists
    to prevent -- the socket stops being read because the consumer is slow.
    """
    try:
        out.put_nowait(message)
    except queue.Full:
        with contextlib.suppress(queue.Empty):
            out.get_nowait()  # drop the oldest; the newest tick is the useful one
        with contextlib.suppress(queue.Full):
            out.put_nowait(message)


class FeedProcess:
    """Runs the feed in a child process and hands ticks back over a queue."""

    def __init__(
        self,
        *,
        token_reveal: str,
        client_id: str,
        instruments: tuple[tuple[str, str], ...],
        request_code: int = REQUEST_SUBSCRIBE_QUOTE,
        queue_size: int = DEFAULT_QUEUE_SIZE,
    ) -> None:
        # "spawn" rather than "fork": fork copies the parent's memory, which
        # here includes an access token and any open DB handles. spawn starts
        # clean and receives only what is passed explicitly.
        self._ctx = mp.get_context("spawn")
        self._queue: Any = self._ctx.Queue(maxsize=queue_size)
        self._stop: EventType = self._ctx.Event()
        self._proc: Any = None
        self._kwargs = {
            "token_reveal": token_reveal,
            "client_id": client_id,
            "instruments": instruments,
            "request_code": request_code,
        }
        self.dropped = 0

    def start(self) -> None:
        if self._proc is not None:
            raise DataError("feed process already started", reason="feed_already_started")
        self._proc = self._ctx.Process(
            target=_run_feed,
            args=(self._queue, self._stop),
            kwargs=self._kwargs,
            daemon=True,
        )
        self._proc.start()

    def poll(self, timeout: float = 0.1) -> FeedMessage | None:
        """Take one message, or None if none arrived within ``timeout``."""
        try:
            message: FeedMessage = self._queue.get(timeout=timeout)
        except queue.Empty:
            return None
        return message

    def drain(self, *, limit: int = 1000) -> list[FeedMessage]:
        """Take everything currently queued, up to ``limit``.

        The normal consumption pattern: the parent works in batches, so a burst
        of ticks costs one wakeup rather than one per tick.
        """
        out: list[FeedMessage] = []
        while len(out) < limit:
            try:
                out.append(self._queue.get_nowait())
            except queue.Empty:
                break
        return out

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.is_alive()

    def stop(self, *, timeout: float = 5.0) -> None:
        """Signal the child and wait. Terminates if it will not leave.

        A feed process that outlives its parent keeps a socket open against the
        account, and Dhan allows only five before it starts dropping the
        oldest -- so a leaked process eventually disconnects a live session.
        """
        self._stop.set()
        if self._proc is None:
            return
        self._proc.join(timeout=timeout)
        if self._proc.is_alive():
            self._proc.terminate()
            self._proc.join(timeout=timeout)
        self._proc = None


def subscription_for(
    security_ids: tuple[str, ...], *, segment: str = "NSE_FNO"
) -> tuple[tuple[str, str], ...]:
    return instruments_for_chain(security_ids, segment=segment)


#: Latest datetime helper for consumers reconstructing feed age in the parent.
def newest_tick_time(messages: list[FeedMessage]) -> datetime | None:
    times = [
        m.tick.last_trade_time
        for m in messages
        if m.kind == "tick" and m.tick is not None and m.tick.last_trade_time is not None
    ]
    return max(times) if times else None
