"""The tick half of the hard-skip dip rule (operator, 2026-10-23, F-123).

A scan whose card carries `dip_watch` (both sides hard-skipped, spread >= 15,
no veto -- see `scoring.hard_skip_dip`) ARMS a watch on the traded strike of
the higher-scored side until the next scan. While armed, every tick of that
leg compares its LTP with the LTP `lookback_s` earlier -- the last tick at or
before `ts - lookback_s`. A fall of MORE than `min_fall_rupees` triggers a BUY.

Pure: no clock, no I/O. The books feed it every F&O tick (to build the
history before a watch is armed) and act on the trigger.

No history that reaches back `lookback_s` -> no LTP 5 minutes ago -> no entry.
A feed loss clears the history: ticks missed during the gap would make the
pre-gap price a fabricated "LTP 5 minutes ago".
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from datetime import time as dtime
from typing import Any

KEEP_S = 900.0  # history kept per leg; must exceed any lookback_s


@dataclass(frozen=True, slots=True)
class Armed:
    slot: datetime
    side: str
    strike: float
    sid: str
    min_fall: float
    lookback_s: float
    note: str


@dataclass(frozen=True, slots=True)
class Trigger:
    ts: datetime
    armed: Armed
    past_ts: datetime
    past: float
    price: float
    fall: float

    def describe(self) -> str:
        a = self.armed
        return (f"dip rule: {a.side} {int(a.strike)} fell Rs{self.fall:.2f} "
                f"({self.past:.2f}@{self.past_ts:%H:%M:%S} -> {self.price:.2f}) "
                f"> Rs{a.min_fall:g} over {a.lookback_s:g}s; armed {a.slot:%H:%M} {a.note}")


class DipWatch:
    def __init__(self, keep_s: float = KEEP_S) -> None:
        self.keep = timedelta(seconds=keep_s)
        self._hist: dict[str, deque[tuple[datetime, float]]] = {}
        self.armed: Armed | None = None

    def arm(self, armed: Armed) -> None:
        if armed.lookback_s >= self.keep.total_seconds():
            raise ValueError(f"lookback_s {armed.lookback_s} exceeds the kept history")
        self.armed = armed

    def disarm(self) -> None:
        self.armed = None

    def clear_history(self) -> None:
        self._hist.clear()

    def price_at(self, sid: str, ts: datetime) -> tuple[datetime, float] | None:
        """The LTP in force at `ts`: the last tick at or before it, or None."""
        h = self._hist.get(sid)
        if not h or h[0][0] > ts:
            return None
        last = None
        for t, p in h:
            if t > ts:
                break
            last = (t, p)
        return last

    def on_tick(self, sid: str, ts: datetime, price: float) -> Trigger | None:
        """Record the tick; return a trigger when the armed leg's fall clears the bar.
        Does not disarm -- the book decides whether the trigger becomes an entry."""
        h = self._hist.setdefault(sid, deque())
        h.append((ts, price))
        # keep one anchor at or before the cut-off, so price_at() can reach back
        cut = ts - self.keep
        while len(h) >= 2 and h[1][0] <= cut:
            h.popleft()
        a = self.armed
        if a is None or sid != a.sid:
            return None
        then = self.price_at(sid, ts - timedelta(seconds=a.lookback_s))
        if then is None:
            return None
        fall = round(then[1] - price, 2)  # paise: 120.05 - 115.05 is 5.00, not 5.000000000000014
        if fall > a.min_fall:
            return Trigger(ts, a, then[0], then[1], price, fall)
        return None


def arm_from_scan(slot: datetime, card: dict[str, Any], strike: float | None, leg: Any, *,
                  position_open: bool, flattened: bool, last_entry: dtime) -> tuple[Armed | None, str]:
    """The scan half, shared by both books: the card's `dip_watch` -> an Armed
    watch on the traded strike, or None and the reason it was not armed."""
    dw = card.get("dip_watch")
    if not dw:
        return None, "no entry"
    side = dw["side"]
    where = f"{side} {'?' if strike is None else int(strike)}"
    if side != card.get("chosen"):
        return None, f"dip watch not armed -- side {side} is not the card's chosen side"
    if position_open:
        return None, "dip watch not armed -- position open"
    if flattened:
        return None, "dip watch not armed -- EOD flat done"
    if slot.time() > last_entry:
        return None, f"dip watch not armed -- no new entries after {last_entry:%H:%M}"
    if strike is None or leg is None or not leg.security_id:
        return None, f"dip watch not armed -- no security id for {where}"
    note = f"adj={dw['adj']}/{dw['other_adj']} spread={dw['spread']}"
    armed = Armed(slot, side, strike, str(leg.security_id), float(dw["min_fall_rupees"]),
                  float(dw["lookback_s"]), note)
    return armed, f"dip watch armed {where} sid={leg.security_id}"


def entry_block(ts: datetime, *, flattened: bool, last_entry: dtime, feed_up: bool | None) -> str | None:
    """Why a trigger may NOT become an entry right now, or None."""
    if flattened:
        return "EOD flat done"
    if ts.time() > last_entry:
        return f"no new entries after {last_entry:%H:%M}"
    if feed_up is False:
        return "tick feed down"
    return None
