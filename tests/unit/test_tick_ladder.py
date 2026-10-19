"""The tick-driven ladder -- the second paper book (operator, 2026-09-29; F-118).

Same rule as the 5m ladder, exits checked on every feed tick. Paper only.
"""

from __future__ import annotations

import csv
import struct
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

from algoframework.core.clock import ist_at
from algoframework.core.contracts import (
    Decision,
    MarketMode,
    OptionQuote,
    Snapshot,
    SourceCapabilities,
    Verdict,
)
from algoframework.data.feed_process import FeedMessage
from algoframework.data.sources.dhan_ws_protocol import FeedCode, Tick
from algoframework.execution.paper_ladder import LadderConfig, LadderCsvWriter, LadderEvent
from algoframework.execution.tick_ladder import TickLadder, TickLadderBook, TickPump

T0 = ist_at(2026, 9, 29, 10, 20, 0)
CFG = LadderConfig(lots=10, target_rupees=3.0, stop_rupees=8.0, max_adds=3)
LOT = 65
SID = "50123"


def _t(seconds: int) -> datetime:
    return T0 + timedelta(seconds=seconds)


def _ladder() -> TickLadder:
    lad = TickLadder(CFG, LOT)
    lad.open(T0, "PE", 22550.0, 42.6)
    return lad


# -- the state machine ---------------------------------------------------------


def test_a_tick_between_the_levels_does_nothing() -> None:
    lad = _ladder()
    assert lad.on_price(_t(1), 44.0) is None
    assert lad.on_price(_t(2), 35.0) is None
    assert lad.is_open()


def test_the_first_tick_touching_the_target_closes_at_the_target() -> None:
    lad = _ladder()
    ev = lad.on_price(_t(1), 45.6)
    assert ev is not None and ev.event == "TARGET"
    assert ev.price == 45.6 and ev.pnl_rupees == 1950.0
    assert not lad.is_open()


def test_a_tick_through_the_target_still_fills_at_the_target_and_notes_the_tick() -> None:
    """Same fill convention as the 5m book, so the books differ only in timing."""
    ev = _ladder().on_price(_t(1), 47.0)
    assert ev is not None and ev.price == 45.6 and "tick 47.0" in ev.note


def test_a_stop_touch_averages_down_at_the_stop_and_restrikes() -> None:
    lad = _ladder()
    ev = lad.on_price(_t(1), 34.0)  # stop 34.6, gapped through
    assert ev is not None and ev.event == "ADD" and ev.price == 34.6
    assert "average down 1/3" in ev.note and "tick 34.0" in ev.note
    assert lad.total_lots == 20 and lad.avg_entry == 38.6
    assert lad.target == 41.6 and lad.stop == 30.6


def test_one_event_per_tick_then_the_new_levels_apply() -> None:
    lad = _ladder()
    assert lad.on_price(_t(1), 34.6) is not None  # ADD
    # The same price again is inside the re-struck band: nothing.
    assert lad.on_price(_t(2), 34.6) is None
    ev = lad.on_price(_t(3), 41.6)
    assert ev is not None and ev.event == "TARGET" and ev.pnl_rupees == 3900.0


def test_the_fourth_stop_closes_the_whole_ladder() -> None:
    lad = _ladder()
    for i, _ in enumerate(range(3), start=1):
        stop = lad.stop
        assert stop is not None
        ev = lad.on_price(_t(i), stop)
        assert ev is not None and ev.event == "ADD"
    stop = lad.stop
    assert stop is not None
    ev = lad.on_price(_t(10), stop - 1.0)
    assert ev is not None and ev.event == "STOP" and ev.price == stop
    assert "ladder exhausted" in ev.note
    assert not lad.is_open()


def test_ticks_at_or_before_the_entry_are_ignored() -> None:
    """A queued tick from before the card must not trade -- that is look-back."""
    lad = _ladder()
    assert lad.on_price(T0, 50.0) is None
    assert lad.on_price(T0 - timedelta(seconds=5), 50.0) is None
    assert lad.is_open()


# -- the book ------------------------------------------------------------------


def _quote() -> OptionQuote:
    return OptionQuote(
        security_id=SID,
        underlying="NIFTY",
        strike=22550.0,
        option_type="PE",
        expiry=date(2026, 9, 29),
        ltp=42.6,
        prev_close=40.0,
        bid=42.5,
        ask=42.7,
        bid_qty=300,
        ask_qty=300,
        oi=1_000_000,
        oi_prev=900_000,
        volume=5_000_000,
        iv_broker=12.0,
        ts_exchange=None,
        ts_receive=T0,
    )


def _snap(ts: datetime = T0) -> Snapshot:
    return Snapshot(
        underlying="NIFTY",
        spot=22600.0,
        vix=None,
        chain={(22550.0, "PE"): _quote()},
        candles={},
        market_mode=MarketMode.NORMAL,
        ts=ts,
        source_caps=SourceCapabilities(name="t", granularity=None, fields={}),
    )


def _card(verdict: str = "ENTER", **leg: object) -> Decision:
    return Decision(
        verdict=Verdict.ENTER if verdict == "ENTER" else Verdict.WATCH,
        side=None,
        instrument=None,
        size_lots=0,
        exit_plan=None,
        degraded_inputs=(),
        reasoning={
            "verdict": verdict,
            "side": "PE",
            "trade_leg": {
                "strike": 22550.0,
                "side": "PE",
                "security_id": SID,
                "entry": 42.6,
                **leg,
            },
        },
        config_stamp="s",
    )


def _book(tmp_path: Path) -> tuple[TickLadderBook, Path, list[LadderEvent]]:
    path = tmp_path / "tick.csv"
    seen: list[LadderEvent] = []
    book = TickLadderBook(CFG, LOT, LadderCsvWriter(path), on_event=seen.append)
    book.set_subscription(frozenset({SID}))
    return book, path, seen


def _rows(path: Path) -> list[dict[str, str]]:
    return list(csv.DictReader(path.open()))


def test_book_opens_on_enter_and_exits_on_the_held_legs_tick(tmp_path: Path) -> None:
    book, path, seen = _book(tmp_path)
    ev = book.on_card(_snap(), _card())
    assert ev is not None and ev.event == "ENTRY" and ev.price == 42.6
    assert book.on_tick("99999", _t(1), 100.0) is None  # another instrument
    out = book.on_tick(SID, _t(2), 45.6)
    assert out is not None and out.event == "TARGET"
    assert [r["event"] for r in _rows(path)] == ["ENTRY", "TARGET"]
    assert [e.event for e in seen] == ["ENTRY", "TARGET"]


def test_book_ignores_watch_cards_and_enters_while_open(tmp_path: Path) -> None:
    book, _, _ = _book(tmp_path)
    assert book.on_card(_snap(), _card("WATCH")) is None
    assert book.on_card(_snap(), _card()) is not None
    assert book.on_card(_snap(_t(300)), _card(entry=30.0)) is None
    assert book.ladder.avg_entry == 42.6


def test_a_leg_outside_the_subscription_is_refused_not_guessed(tmp_path: Path) -> None:
    book, path, _ = _book(tmp_path)
    ev = book.on_card(_snap(), _card(security_id="77777"))
    assert ev is not None and ev.event == "REFUSED" and "subscription" in ev.note
    assert not book.ladder.is_open()
    assert _rows(path)[0]["price"] == ""


def test_before_the_feed_is_subscribed_entries_are_refused(tmp_path: Path) -> None:
    path = tmp_path / "t.csv"
    book = TickLadderBook(CFG, LOT, LadderCsvWriter(path))
    ev = book.on_card(_snap(), _card())
    assert ev is not None and ev.event == "REFUSED"


def test_a_card_with_no_security_id_is_refused(tmp_path: Path) -> None:
    book, _, _ = _book(tmp_path)
    ev = book.on_card(_snap(), _card(security_id=""))
    assert ev is not None and ev.event == "REFUSED" and "security id" in ev.note


def test_a_card_with_no_entry_price_is_refused(tmp_path: Path) -> None:
    book, _, _ = _book(tmp_path)
    ev = book.on_card(_snap(), _card(entry=None))
    assert ev is not None and ev.event == "REFUSED" and ev.price is None


def test_a_refused_trade_leg_is_refused(tmp_path: Path) -> None:
    book, _, _ = _book(tmp_path)
    d = _card()
    r = dict(d.reasoning)
    r.pop("trade_leg")
    r["trade_leg_refused"] = "no quote for 22550 PE"
    ev = book.on_card(_snap(), replace(d, reasoning=r))
    assert ev is not None and ev.event == "REFUSED" and "22550" in ev.note


def test_feed_down_is_logged_once_and_blocks_new_entries(tmp_path: Path) -> None:
    book, path, _ = _book(tmp_path)
    book.on_feed_down(T0, "ws_reconnect_exhausted")
    book.on_feed_down(T0, "stopped")
    ev = book.on_card(_snap(), _card())
    assert ev is not None and ev.event == "REFUSED" and "feed down" in ev.note
    assert [r["event"] for r in _rows(path)] == ["FEED_DOWN", "REFUSED"]


def test_a_gap_is_logged_only_while_a_position_is_open(tmp_path: Path) -> None:
    book, path, _ = _book(tmp_path)
    book.on_gap(T0, 3.0, "reconnected")
    book.on_card(_snap(), _card())
    book.on_gap(_t(5), 3.2, "reconnected")
    book.on_gap(_t(6), None, "reconnected")
    rows = _rows(path)
    assert [r["event"] for r in rows] == ["ENTRY", "GAP", "GAP"]
    assert "3.2s" in rows[1]["note"] and "unknown length" in rows[2]["note"]
    assert rows[1]["pnl_rupees"] == ""


def test_flatten_uses_the_last_tick_seen(tmp_path: Path) -> None:
    book, _, _ = _book(tmp_path)
    book.on_card(_snap(), _card())
    book.on_tick(SID, _t(10), 41.0)
    ev = book.flatten(_t(20))
    assert ev is not None and ev.event == "EOD" and ev.price == 41.0
    assert ev.pnl_rupees == round((41.0 - 42.6) * 10 * LOT, 2)


def test_flatten_with_no_tick_ever_seen_is_refused(tmp_path: Path) -> None:
    """GUARDRAILS rule 2: no price is a refusal, never the entry or a zero."""
    book, _, _ = _book(tmp_path)
    book.on_card(_snap(), _card())
    ev = book.flatten(_t(20))
    assert ev is not None and ev.event == "REFUSED" and ev.price is None


def test_flatten_when_flat_does_nothing(tmp_path: Path) -> None:
    book, _, _ = _book(tmp_path)
    assert book.flatten(T0) is None


# -- the pump ------------------------------------------------------------------


def _tick(ltp: float | None, seconds: int, sid: str = SID) -> FeedMessage:
    return FeedMessage(
        kind="tick",
        tick=Tick(
            security_id=sid,
            exchange_segment=2,
            code=FeedCode.TICKER,
            ltp=ltp,
            last_trade_time=_t(seconds),
        ),
    )


class FakeQueue:
    def __init__(self, messages: list[FeedMessage], *, alive: bool = True) -> None:
        self.messages = list(messages)
        self.alive = alive

    def poll(self, timeout: float = 0.1) -> FeedMessage | None:
        return self.messages.pop(0) if self.messages else None

    def drain(self, *, limit: int = 1000) -> list[FeedMessage]:
        out, self.messages = self.messages[:limit], self.messages[limit:]
        return out

    def is_alive(self) -> bool:
        return self.alive


def test_pump_drives_the_book_and_stops_on_feed_end(tmp_path: Path) -> None:
    book, path, _ = _book(tmp_path)
    book.on_card(_snap(), _card())
    feed = FakeQueue(
        [
            _tick(44.0, 1),
            _tick(None, 2),  # a packet with no price is skipped, not zeroed
            FeedMessage(kind="gap", payload={"seconds": 2.5, "reason": "reconnected"}),
            _tick(45.6, 3),
            FeedMessage(kind="error", payload={"reason": "ws_text_frame"}),
            _tick(1.0, 4),  # never reached
        ]
    )
    pump = TickPump(feed, book, now=lambda: _t(99))
    pump.run()
    assert [r["event"] for r in _rows(path)] == ["ENTRY", "GAP", "TARGET", "FEED_DOWN"]
    assert pump.stats.ticks == 2 and pump.stats.events == 1 and pump.stats.gaps == 1


def test_pump_marks_the_feed_down_when_the_process_dies_silently(tmp_path: Path) -> None:
    book, path, _ = _book(tmp_path)
    TickPump(FakeQueue([], alive=False), book, now=lambda: T0).run()
    assert _rows(path)[0]["event"] == "FEED_DOWN"


def test_pump_rounds_float32_feed_prices_so_an_exact_touch_counts(tmp_path: Path) -> None:
    """Dhan packs LTP as float32. Unrounded, a tick exactly AT the Rs45.60
    target arrives as 45.5999984 and silently misses it."""
    f32 = struct.unpack("<f", struct.pack("<f", 45.6))[0]
    assert f32 < 45.6  # the trap, demonstrated
    book, path, _ = _book(tmp_path)
    book.on_card(_snap(), _card())
    TickPump(FakeQueue([_tick(f32, 1)], alive=False), book, now=lambda: T0).run()
    assert [r["event"] for r in _rows(path)][:2] == ["ENTRY", "TARGET"]
