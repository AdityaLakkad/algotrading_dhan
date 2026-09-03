"""Queue handoff semantics. No sockets, no child process spawned.

The process boundary itself is exercised in tests/integration; these pin the
part that is easy to get subtly wrong -- what happens when the consumer falls
behind.
"""

from __future__ import annotations

import queue

import pytest

from algoframework.core.clock import ist_at
from algoframework.data.feed_process import (
    FeedMessage,
    FeedProcess,
    _put_newest,
    newest_tick_time,
    subscription_for,
)
from algoframework.data.sources.dhan_ws_protocol import FeedCode, Tick


def tick(sec_id: str = "46991", ltp: float = 140.9, minute: int = 5) -> Tick:
    return Tick(
        security_id=sec_id,
        exchange_segment=2,
        code=FeedCode.TICKER,
        ltp=ltp,
        last_trade_time=ist_at(2026, 8, 27, 12, minute),
    )


def test_a_full_queue_drops_the_OLDEST_not_the_newest() -> None:
    """The uncomfortable but correct choice.

    If the consumer cannot keep up, the newest tick is the one worth having --
    a stale price is worse than a missing one. Blocking instead would stop the
    socket being read, which is the failure this whole module prevents.
    """
    q: queue.Queue[FeedMessage] = queue.Queue(maxsize=3)
    for i in range(6):
        _put_newest(q, FeedMessage(kind="tick", tick=tick(ltp=float(i))))

    kept = [q.get_nowait() for _ in range(3)]
    prices = [m.tick.ltp for m in kept if m.tick]
    assert prices == [3.0, 4.0, 5.0], "expected the three NEWEST ticks"


def test_put_never_blocks_even_when_full() -> None:
    """A blocking put here is a socket that stops being read."""
    q: queue.Queue[FeedMessage] = queue.Queue(maxsize=1)
    for _ in range(100):
        _put_newest(q, FeedMessage(kind="tick", tick=tick()))  # must return promptly
    assert q.qsize() == 1


def test_gaps_and_ticks_share_one_ordered_channel() -> None:
    """A gap between two ticks must arrive between them, not out of band."""
    q: queue.Queue[FeedMessage] = queue.Queue(maxsize=10)
    _put_newest(q, FeedMessage(kind="tick", tick=tick(minute=1)))
    _put_newest(q, FeedMessage(kind="gap", payload={"seconds": 3.0}))
    _put_newest(q, FeedMessage(kind="tick", tick=tick(minute=2)))
    kinds = [q.get_nowait().kind for _ in range(3)]
    assert kinds == ["tick", "gap", "tick"]


def test_newest_tick_time_ignores_control_messages() -> None:
    messages = [
        FeedMessage(kind="tick", tick=tick(minute=1)),
        FeedMessage(kind="gap", payload={"seconds": 1.0}),
        FeedMessage(kind="tick", tick=tick(minute=9)),
        FeedMessage(kind="stopped"),
    ]
    newest = newest_tick_time(messages)
    assert newest is not None and newest.minute == 9
    assert newest_tick_time([FeedMessage(kind="stopped")]) is None


def test_subscription_helper_builds_pairs() -> None:
    assert subscription_for(("46991",)) == (("NSE_FNO", "46991"),)


def test_starting_twice_refuses() -> None:
    proc = FeedProcess(token_reveal="t", client_id="1", instruments=(("NSE_FNO", "1"),))
    proc._proc = object()  # pretend it is running, without spawning
    from algoframework.core.errors import DataError

    with pytest.raises(DataError, match="already started"):
        proc.start()


def test_stop_is_safe_before_start() -> None:
    FeedProcess(token_reveal="t", client_id="1", instruments=(("NSE_FNO", "1"),)).stop()


def test_spawn_context_is_used_not_fork() -> None:
    """fork would copy the parent's memory, including the access token and any
    open DB handles. spawn starts clean and receives only what is passed."""
    proc = FeedProcess(token_reveal="t", client_id="1", instruments=(("NSE_FNO", "1"),))
    assert "spawn" in type(proc._ctx).__name__.lower() or proc._ctx.get_start_method() == "spawn"
