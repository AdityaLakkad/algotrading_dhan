"""The tick half of the hard-skip dip rule (operator, 2026-10-23, F-123).

The scan half (both sides hard-skipped, spread >= 15, no veto -> `dip_watch`)
is tested in the trading repo's `tests/unit/test_iof.py` and kept in parity by
`test_parity.py`. Here: the rolling 5-minute fall, and both books acting on it.
The operator's example: PE 17 vs CE 1, PE LTP 120 five minutes ago, 114 now ->
fall 6 > 5 -> BUY PE. A fall of exactly 5 does not enter.
"""

from __future__ import annotations

import csv
import sys
from datetime import datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from monitor.dhan import IST
from monitor.dip import Armed, DipWatch
from monitor.executor import Executor
from monitor.models import Leg
from monitor.paper import PaperBook, PaperConfig

T0 = datetime(2026, 10, 23, 10, 0, 0, tzinfo=IST)
SID = "777"
LADDER = PaperConfig(lots=10, lot_size=65, target_pts=3.0, stop_pts=8.0, max_adds=3)


def at(sec: float) -> datetime:
    return T0 + timedelta(seconds=sec)


def armed(slot: datetime = T0, sid: str = SID) -> Armed:
    return Armed(slot, "PE", 25000.0, sid, 5.0, 300.0, "adj=17/1 spread=16")


# -- the rolling fall ---------------------------------------------------------


def test_the_operators_example_fires() -> None:
    w = DipWatch()
    w.on_tick(SID, at(-300), 120.0)
    w.arm(armed())
    trig = w.on_tick(SID, at(0), 114.0)
    assert trig is not None and trig.fall == 6.0 and trig.past == 120.0 and trig.price == 114.0
    assert "fell Rs6.00" in trig.describe()


def test_a_fall_of_exactly_5_does_not_fire() -> None:
    w = DipWatch()
    w.on_tick(SID, at(-300), 120.05)
    w.arm(armed())
    assert w.on_tick(SID, at(0), 115.05) is None  # 5.000000000000014 in floats: still exactly 5
    assert w.on_tick(SID, at(1), 115.0) is not None  # 5.05 > 5


def test_the_reference_is_the_ltp_in_force_five_minutes_ago() -> None:
    w = DipWatch()
    w.on_tick(SID, at(-400), 130.0)
    w.on_tick(SID, at(-301), 121.0)  # the last tick at or before t-300
    w.on_tick(SID, at(-200), 140.0)  # inside the window: not the reference
    w.arm(armed())
    assert w.on_tick(SID, at(0), 116.0) is None  # 121 - 116 = 5, not > 5
    assert w.on_tick(SID, at(1), 115.5).past == 121.0


def test_no_history_five_minutes_back_means_no_entry() -> None:
    w = DipWatch()
    w.on_tick(SID, at(-299), 150.0)
    w.arm(armed())
    assert w.on_tick(SID, at(0), 100.0) is None


def test_a_rise_never_fires() -> None:
    w = DipWatch()
    w.on_tick(SID, at(-300), 100.0)
    w.arm(armed())
    assert w.on_tick(SID, at(0), 120.0) is None


def test_only_the_armed_leg_fires_and_only_while_armed() -> None:
    w = DipWatch()
    for sid in (SID, "888"):
        w.on_tick(sid, at(-300), 120.0)
    assert w.on_tick(SID, at(0), 100.0) is None  # not armed
    w.arm(armed())
    assert w.on_tick("888", at(1), 100.0) is None
    w.disarm()
    assert w.on_tick(SID, at(2), 100.0) is None


def test_feed_loss_clears_the_history() -> None:
    w = DipWatch()
    w.on_tick(SID, at(-300), 120.0)
    w.clear_history()
    w.arm(armed())
    assert w.on_tick(SID, at(0), 100.0) is None


def test_history_is_pruned_but_keeps_an_anchor() -> None:
    w = DipWatch(keep_s=600)
    for i in range(0, 1200, 10):
        w.on_tick(SID, at(i - 1200), 200.0 - i / 100)
    assert w.price_at(SID, at(-600)) is not None
    assert w.price_at(SID, at(-700)) is None


def test_a_lookback_longer_than_the_history_is_refused() -> None:
    with pytest.raises(ValueError):
        DipWatch(keep_s=300).arm(armed())


# -- the books ----------------------------------------------------------------


def dip_card(side: str = "PE", watch: bool = True) -> dict[str, Any]:
    dw = {"side": side, "adj": 17, "other_adj": 1, "spread": 16, "min_fall_rupees": 5.0, "lookback_s": 300.0}
    return {"verdict": "SKIP", "chosen": side, "atm": 25000.0, "decision": "SKIP", "tier": None,
            "sides": {}, "spread": 16, "spot": 25010.0, "reasons": ["dip rule"],
            "dip_watch": dw if watch else None}


def chain(sid: str = SID) -> dict[float, dict[str, Leg]]:
    return {25000.0: {"PE": Leg(ltp=120.0, security_id=sid), "CE": Leg(ltp=90.0, security_id="1")}}


class Clock:
    def __init__(self) -> None:
        self.t = T0

    def __call__(self) -> datetime:
        return self.t


def ladder(tmp: Path, cfg: PaperConfig = LADDER) -> PaperBook:
    return PaperBook(cfg, tmp, T0.date(), now=Clock())


def rows(path: Path) -> list[dict[str, str]]:
    with path.open(newline="") as fh:
        return list(csv.DictReader(fh))


@pytest.mark.parametrize("make", [ladder])
def test_a_book_buys_the_dip_at_the_tick(tmp_path: Path, make: Any) -> None:
    b = make(tmp_path)
    b.on_tick(SID, at(-300), 120.0)  # history from before the scan
    assert b.on_scan(T0, dip_card(), chain(), 50.0) == f"dip watch armed PE 25000 sid={SID}"
    assert b.snapshot()["dip_watch"]["sid"] == SID
    assert b.on_tick(SID, at(10), 115.0) is None  # 5.00, not > 5
    ev = b.on_tick(SID, at(11), 114.0)
    assert ev.event == "ENTRY" and ev.side == "PE" and ev.strike == 25000
    assert ev.ts == at(11) and "fell Rs6.00" in ev.note and ev.note.endswith(f"sid={SID}")
    assert b.snapshot()["dip_watch"] is None  # one shot
    assert b.snapshot()["position"]["side"] == "PE"


def test_the_ladder_entry_survives_a_restart(tmp_path: Path) -> None:
    b = ladder(tmp_path)
    b.on_tick(SID, at(-300), 120.0)
    b.on_scan(T0, dip_card(), chain(), 50.0)
    b.on_tick(SID, at(1), 114.0)
    b.close()
    again = ladder(tmp_path)
    pos = again.snapshot()["position"]
    assert pos["avg_entry"] == 114.0 and pos["security_id"] == SID
    assert again.on_tick(SID, at(2), 117.0).event == "TARGET"


@pytest.mark.parametrize("make", [ladder])
def test_the_watch_ends_at_the_next_scan(tmp_path: Path, make: Any) -> None:
    b = make(tmp_path)
    b.on_tick(SID, at(-300), 120.0)
    b.on_scan(T0, dip_card(), chain(), 50.0)
    assert b.on_scan(at(300), dip_card(watch=False), chain(), 50.0) == "no entry"
    assert b.on_tick(SID, at(301), 100.0) is None
    assert b.snapshot()["position"] is None


@pytest.mark.parametrize("make", [ladder])
def test_no_watch_after_the_last_entry_time(tmp_path: Path, make: Any) -> None:
    b = make(tmp_path)
    late = T0.replace(hour=15, minute=20)
    assert b.on_scan(late, dip_card(), chain(), 50.0) == "dip watch not armed -- no new entries after 15:15"


@pytest.mark.parametrize("make", [ladder])
def test_no_watch_without_a_security_id(tmp_path: Path, make: Any) -> None:
    assert make(tmp_path).on_scan(T0, dip_card(), chain(sid=""), 50.0).startswith("dip watch not armed")


@pytest.mark.parametrize("make", [ladder])
def test_a_trigger_after_the_last_entry_time_is_refused(tmp_path: Path, make: Any) -> None:
    b = make(tmp_path)
    slot = T0.replace(hour=15, minute=15)
    b.on_tick(SID, slot - timedelta(seconds=300), 120.0)
    b.on_scan(slot, dip_card(), chain(), 50.0)
    ev = b.on_tick(SID, slot + timedelta(seconds=30), 110.0)
    assert ev.event == "REFUSED" and "no new entries after 15:15" in ev.note
    assert b.snapshot()["position"] is None and b.snapshot()["dip_watch"] is None


@pytest.mark.parametrize("make", [ladder])
def test_a_trigger_with_the_feed_down_is_refused(tmp_path: Path, make: Any) -> None:
    b = make(tmp_path)
    b.on_feed(True)
    b.on_tick(SID, at(-300), 120.0)
    b.on_scan(T0, dip_card(), chain(), 50.0)
    b.on_feed(False)  # also clears the history
    b.on_feed(True)
    assert b.on_tick(SID, at(5), 100.0) is None  # no reference price any more
    assert b.snapshot()["position"] is None


def test_a_dip_card_does_not_arm_while_a_position_is_open(tmp_path: Path) -> None:
    b = ladder(tmp_path)
    b.on_tick(SID, at(-300), 120.0)
    b.on_scan(T0, dip_card(), chain(), 50.0)
    b.on_tick(SID, at(1), 114.0)
    assert b.on_scan(at(300), dip_card(), chain(), 50.0) == "dip watch not armed -- position open"


def test_the_executor_holds_the_armed_leg(tmp_path: Path) -> None:
    ex = Executor.__new__(Executor)
    ex.book = ladder(tmp_path)
    assert ex.held() == []
    ex.book.dip.arm(armed())
    assert ex.held() == [SID]


def test_the_shipped_last_entry_is_1515() -> None:
    assert LADDER.last_entry == dtime(15, 15)
