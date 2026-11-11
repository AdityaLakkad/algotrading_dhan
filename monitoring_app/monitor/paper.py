"""Paper trading inside the monitor -- the averaging ladder on live ticks.

Replaces the framework's `run_paper` session for the operator (2026-10-05).
It places **no orders**: there is no broker in this app. Everything it does is
a simulated fill written to logs in the framework's own formats, plus a per-trade
file (`<strategy>_trades_<day>.csv`) carrying each trade's max upside and max
drawdown in rupees.

Logs live in a dated folder: `<log_dir>/<YYYYMMDD>/<strategy>_<kind>_<YYYYMMDD>.<ext>`.

**Excursions.** From the entry until the trade closes (target, final stop or EOD)
the ladder marks the whole position to market on every tick and keeps the best
and worst unrealized P&L in rupees: `max_upside_rupees` (>= 0) and
`max_drawdown_rupees` (<= 0, a negative P&L). The tick that triggers an exit is
marked at the FILL price, so a gap through the target never inflates the upside
beyond what the trade booked. A position restored after an app restart lost its
earlier ticks: its row says `excursion_complete=0` rather than guess.

The rule, as the operator stated it:

* scan on the wall-clock 5-minute grid, **09:30:00 to 15:25:00** inclusive;
* a scan whose verdict is **ENTER** (TAKE or LOG-ONLY, as the framework's
  ladder) opens `lots` of the trade leg -- ATM offset by
  `ladder.strike_selection` (atm: the strike nearest spot; otm_1: CE one step above ATM, PE one below), the
  same leg the framework's ladder buys. An unusable leg is REFUSED, never a
  quiet fallback to ATM;
* **target = avg_entry + 3**, **stop = avg_entry - 8** (premium points);
* a stop hit **averages down**: the same lot count is added at the stop, the
  average is recomputed and both levels re-struck. At most 3 times;
* the **4th stop closes** the position; a target hit closes it;
* one position at a time -- ENTER scans while one is open are ignored;
* target / stop are checked on **every WebSocket tick** of the held leg (the
  framework's tick ladder, F-118). Fills use that book's convention: TARGET at
  the target, ADD at the stop, final STOP at the stop; the tick that triggered
  is written to `note` so gap slippage stays visible;
* no new entry after `last_entry` (15:15); scans keep logging to 15:25;
* still open at `eod_flat` (15:25) -> flattened at the last tick seen.

Prices are never invented: no LTP or no security id for the leg -> REFUSED;
a flatten with no tick ever seen -> REFUSED, the position left unpriced.

`Ladder` is pure (no I/O, no clock). `PaperBook` owns the logs and the lock.
"""

from __future__ import annotations

import csv
import json
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import Any

from .dip import DipWatch, Trigger, arm_from_scan, entry_block

LADDER_COLUMNS = [
    "ts_ist", "event", "side", "strike", "price", "lots", "total_lots",
    "avg_entry", "target", "stop", "adds_used", "pnl_rupees", "note",
]

SIGNAL_COLUMNS = [
    "ts_ist", "index", "spot", "dte", "regime", "vix_chg", "pcr", "chosen_side", "tier",
    *(f"d{i}" for i in range(1, 13)),
    "raw", "cluster_disc", "adj", "weighted_adj", "ce_adj", "pe_adj", "verdict",
    "anti_traps", "live", "lots", "decision", "reasons",
]

_SIDE_COLS = ("raw", "cluster_disc", "adj", "hard_skips")
BOTH_SIDES_COLUMNS = [
    "ts_ist", "index", "spot", "atm_strike", "dte", "regime", "vix_chg", "pcr",
    *(f"ce_d{i}" for i in range(1, 13)), *(f"ce_{c}" for c in _SIDE_COLS),
    *(f"pe_d{i}" for i in range(1, 13)), *(f"pe_{c}" for c in _SIDE_COLS),
    "spread", "spread_rule_fired", "chosen_side", "tier", "verdict", "live", "lots",
    "anti_traps", "entry_ref", "trade_strike", "trade_entry",
]

TRADE_COLUMNS = [
    "trade_no", "entry_ts", "exit_ts", "side", "strike", "total_lots", "adds", "avg_entry",
    "exit_event", "exit_price", "pnl_rupees", "max_upside_rupees", "max_drawdown_rupees",
    "excursion_complete",
]

CLOSING = ("TARGET", "STOP", "EOD")
OPENING = ("ENTRY", "ADD")


# ---------------------------------------------------------------------------
# Config and schedule
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PaperConfig:
    lots: int
    lot_size: int
    target_pts: float = 3.0
    stop_pts: float = 8.0
    max_adds: int = 3
    strike_selection: str = "atm"  # atm | itm_1 | otm_1
    first_scan: dtime = dtime(9, 30)
    last_scan: dtime = dtime(15, 25)
    every_min: int = 5
    last_entry: dtime = dtime(15, 15)  # scans after this still log, never open
    eod_flat: dtime = dtime(15, 25)


def scan_times(cfg: PaperConfig) -> list[dtime]:
    out, t = [], datetime.combine(date.min, cfg.first_scan)
    end = datetime.combine(date.min, cfg.last_scan)
    while t <= end:
        out.append(t.time())
        t += timedelta(minutes=cfg.every_min)
    return out


def next_scan(now: datetime, cfg: PaperConfig) -> datetime | None:
    """The first grid slot strictly after `now` today, or None if the day's grid is spent."""
    if now.weekday() >= 5:
        return None
    for t in scan_times(cfg):
        slot = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        if slot > now:
            return slot
    return None


def trade_strike(atm: float, step: float, side: str, selection: str) -> float | None:
    """The strike the ladder BUYS. otm_1: CE above ATM, PE below; itm_1 the reverse."""
    if selection == "atm":
        return atm
    sign = {"otm_1": 1, "itm_1": -1}.get(selection)
    if sign is None:
        return None
    return atm + sign * step if side == "CE" else atm - sign * step


# ---------------------------------------------------------------------------
# The pure ladder
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LadderEvent:
    ts: datetime
    event: str  # ENTRY | ADD | TARGET | STOP | EOD | REFUSED | GAP
    side: str
    strike: float | None
    price: float | None
    lots: int
    total_lots: int
    avg_entry: float | None
    target: float | None
    stop: float | None
    adds_used: int
    pnl_rupees: float | None = None
    note: str = ""


class Ladder:
    """State machine for one position at a time. Time comes from the caller."""

    def __init__(self, cfg: PaperConfig) -> None:
        self.cfg = cfg
        self.side = ""
        self.strike = 0.0
        self.security_id = ""
        self.total_lots = 0
        self.avg_entry: float | None = None
        self.adds_used = 0
        self.opened_at: datetime | None = None
        self._cost = 0.0
        self.max_up = 0.0
        self.max_dd = 0.0
        self.excursion_complete = True
        self.last_closed: tuple[float, float, bool] | None = None  # (max_up, max_dd, complete) of the last close

    def is_open(self) -> bool:
        return self.total_lots > 0

    @property
    def target(self) -> float | None:
        return None if self.avg_entry is None else round(self.avg_entry + self.cfg.target_pts, 2)

    @property
    def stop(self) -> float | None:
        return None if self.avg_entry is None else round(self.avg_entry - self.cfg.stop_pts, 2)

    def open(self, ts: datetime, side: str, strike: float, sid: str, entry: float) -> LadderEvent:
        if self.is_open():
            raise RuntimeError("ladder already open -- one position at a time")
        self.side, self.strike, self.security_id = side, strike, sid
        self.total_lots = self.cfg.lots
        self._cost = entry * self.cfg.lots
        self.avg_entry = round(entry, 2)
        self.adds_used = 0
        self.opened_at = ts
        self.max_up = self.max_dd = 0.0
        self.excursion_complete = True
        return self._event(ts, "ENTRY", entry, self.cfg.lots)

    def restore(self, side: str, strike: float, sid: str, total_lots: int, avg: float,
                adds_used: int, opened_at: datetime) -> None:
        """Re-open a position recorded in today's ladder log (app restart)."""
        self.side, self.strike, self.security_id = side, strike, sid
        self.total_lots, self.avg_entry, self.adds_used = total_lots, avg, adds_used
        self._cost = avg * total_lots
        self.opened_at = opened_at
        self.max_up = self.max_dd = 0.0
        self.excursion_complete = False  # ticks before the restart are gone

    def on_price(self, ts: datetime, price: float) -> LadderEvent | None:
        """One tick. At most one event per tick: after an add the re-struck
        levels apply from the next tick."""
        if not self.is_open() or (self.opened_at is not None and ts <= self.opened_at):
            return None
        target, stop = self.target, self.stop
        assert target is not None and stop is not None
        seen = f"tick {round(price, 2)}"
        if price >= target:
            self._mark(target)
            return self._close(ts, target, "TARGET", seen)
        if price <= stop:
            self._mark(stop)
            if self.adds_used < self.cfg.max_adds:
                return self._add(ts, stop, seen)
            return self._close(ts, stop, "STOP", f"stop #{self.cfg.max_adds + 1} -- ladder exhausted; {seen}")
        self._mark(price)
        return None

    def flatten(self, ts: datetime, price: float, note: str) -> LadderEvent | None:
        if not self.is_open():
            return None
        self._mark(price)
        return self._close(ts, price, "EOD", note)

    def unrealized(self, price: float) -> float | None:
        if not self.is_open() or self.avg_entry is None:
            return None
        return round((price - self.avg_entry) * self.total_lots * self.cfg.lot_size, 2)

    def _mark(self, price: float) -> None:
        """Fold the whole position's unrealized P&L at `price` into the running extremes."""
        pnl = self.unrealized(price)
        if pnl is not None:
            self.max_up, self.max_dd = max(self.max_up, pnl), min(self.max_dd, pnl)

    def _add(self, ts: datetime, price: float, seen: str) -> LadderEvent:
        self._cost += price * self.cfg.lots
        self.total_lots += self.cfg.lots
        self.avg_entry = round(self._cost / self.total_lots, 2)
        self.adds_used += 1
        return self._event(ts, "ADD", price, self.cfg.lots,
                           note=f"average down {self.adds_used}/{self.cfg.max_adds}; {seen}")

    def _close(self, ts: datetime, price: float, event: str, note: str) -> LadderEvent:
        assert self.avg_entry is not None
        pnl = round((price - self.avg_entry) * self.total_lots * self.cfg.lot_size, 2)
        self.last_closed = (round(self.max_up, 2), round(self.max_dd, 2), self.excursion_complete)
        ev = LadderEvent(ts, event, self.side, self.strike, round(price, 2), self.total_lots, 0,
                         self.avg_entry, self.target, self.stop, self.adds_used, pnl, note)
        self.total_lots, self.avg_entry, self._cost, self.adds_used = 0, None, 0.0, 0
        self.opened_at, self.security_id = None, ""
        return ev

    def _event(self, ts: datetime, event: str, price: float, lots: int, note: str = "") -> LadderEvent:
        return LadderEvent(ts, event, self.side, self.strike, round(price, 2), lots, self.total_lots,
                           self.avg_entry, self.target, self.stop, self.adds_used, None, note)


def refusal(ts: datetime, side: str, strike: float | None, note: str) -> LadderEvent:
    return LadderEvent(ts, "REFUSED", side, strike, None, 0, 0, None, None, None, 0, None, note)


# ---------------------------------------------------------------------------
# Trades, derived from the event stream (the UI and the restore both use this)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Trade:
    no: int
    side: str
    strike: float | None
    entry_ts: str
    entry_price: float | None
    adds: int = 0
    total_lots: int = 0
    avg_entry: float | None = None
    target: float | None = None
    stop: float | None = None
    exit_ts: str | None = None
    exit_event: str | None = None
    exit_price: float | None = None
    pnl_rupees: float | None = None
    status: str = "OPEN"
    fills: list[str] = field(default_factory=list)


def trades_from_events(events: list[dict[str, Any]]) -> list[Trade]:
    """Group ladder rows (dicts keyed by LADDER_COLUMNS) into trades."""
    out: list[Trade] = []
    cur: Trade | None = None
    for e in events:
        kind = e.get("event")
        if kind == "ENTRY":
            cur = Trade(no=len(out) + 1, side=e["side"], strike=_f(e.get("strike")),
                        entry_ts=str(e["ts_ist"]), entry_price=_f(e.get("price")))
            out.append(cur)
        if cur is None:
            continue
        if kind in OPENING:
            if kind == "ADD":
                cur.adds += 1
            cur.fills.append(f"{str(e['ts_ist'])[11:19]} {kind} {e.get('lots')}@{e.get('price')}")
            cur.total_lots = int(_f(e.get("total_lots")) or 0)
            cur.avg_entry, cur.target, cur.stop = _f(e.get("avg_entry")), _f(e.get("target")), _f(e.get("stop"))
        elif kind in CLOSING:
            cur.exit_ts, cur.exit_event, cur.exit_price = str(e["ts_ist"]), kind, _f(e.get("price"))
            cur.pnl_rupees = _f(e.get("pnl_rupees"))
            cur.status = "WIN" if (cur.pnl_rupees or 0) > 0 else "LOSS" if (cur.pnl_rupees or 0) < 0 else "FLAT"
            cur = None
        elif kind == "REFUSED" and int(_f(e.get("total_lots")) or 0) > 0:
            cur.status = "UNPRICED"
    return out


def _f(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# CSV rows from a monitor card (same columns as the framework's writers)
# ---------------------------------------------------------------------------


def _num(v: Any) -> Any:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


def _blank(v: Any) -> Any:
    return "" if v is None else v


def _traps(card: dict[str, Any]) -> str:
    return "+".join(k.lower() for k, v in (card.get("at") or {}).items() if v)


def signal_row(ts: datetime, card: dict[str, Any]) -> list[Any]:
    sides = card.get("sides") or {}
    chosen = sides.get(card.get("chosen") or "")
    scores = chosen.scores if chosen is not None else {}
    ce, pe = sides.get("CE"), sides.get("PE")
    return [
        f"{ts:%Y-%m-%d %H:%M:%S}", card.get("index"), _num(card.get("spot")), _blank(card.get("dte")),
        _blank(card.get("regime")), _blank(card.get("vix_chg")), _blank(card.get("pcr")),
        _blank(card.get("chosen")), _blank(card.get("tier")),
        *(_num(scores.get(f"d{i}")) for i in range(1, 13)),
        _num(chosen.raw) if chosen else "", _num(chosen.discount) if chosen else "",
        _num(chosen.adj) if chosen else "", _num(card.get("weighted_adj")),
        _num(ce.adj) if ce else "", _num(pe.adj) if pe else "",
        card.get("verdict"), _traps(card), int(bool(card.get("live"))), _blank(card.get("lots")),
        card.get("decision"), " | ".join(card.get("reasons") or []),
    ]


def both_sides_row(ts: datetime, card: dict[str, Any], trade: tuple[Any, Any]) -> list[Any]:
    sides = card.get("sides") or {}

    def block(side: str) -> list[Any]:
        r = sides.get(side)
        if r is None:
            return [""] * 16
        return [*(_num(r.scores.get(f"d{i}")) for i in range(1, 13)),
                _num(r.raw), _num(r.discount), _num(r.adj), ",".join(r.vetoes)]

    return [
        f"{ts:%Y-%m-%d %H:%M:%S}", card.get("index"), _num(card.get("spot")), _num(card.get("atm")),
        _blank(card.get("dte")), _blank(card.get("regime")), _blank(card.get("vix_chg")), _blank(card.get("pcr")),
        *block("CE"), *block("PE"),
        _num(card.get("spread")), int(bool(card.get("spread_rule_fired"))), _blank(card.get("chosen")),
        _blank(card.get("tier")), card.get("verdict"), int(bool(card.get("live"))), _blank(card.get("lots")),
        _traps(card), _num(card.get("entry_ref")), _num(trade[0]), _num(trade[1]),
    ]


def ladder_row(ev: LadderEvent) -> list[Any]:
    return [
        f"{ev.ts:%Y-%m-%d %H:%M:%S}", ev.event, ev.side, "" if ev.strike is None else int(ev.strike),
        _blank(ev.price), ev.lots, ev.total_lots, _blank(ev.avg_entry), _blank(ev.target),
        _blank(ev.stop), ev.adds_used, _blank(ev.pnl_rupees), ev.note,
    ]


class CsvLog:
    """Append-only; header written once."""

    def __init__(self, path: Path, columns: list[str]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fresh = not path.exists() or path.stat().st_size == 0
        self.path = path
        self._fh = path.open("a", newline="", encoding="utf-8")
        self._w = csv.writer(self._fh)
        if fresh:
            self._w.writerow(columns)
            self._fh.flush()

    def write(self, row: list[Any]) -> None:
        self._w.writerow(row)
        self._fh.flush()

    def close(self) -> None:
        self._fh.close()


class RunLog:
    """JSON lines, one object per event -- the shape of the framework's run log."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._fh = path.open("a", encoding="utf-8")

    def write(self, event: str, level: str = "info", **kw: Any) -> None:
        rec = {**kw, "event": event, "level": level, "timestamp": datetime.now().isoformat()}
        self._fh.write(json.dumps(rec, default=str) + "\n")
        self._fh.flush()

    def close(self) -> None:
        self._fh.close()


def read_ladder_csv(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


# ---------------------------------------------------------------------------
# The book
# ---------------------------------------------------------------------------


class PaperBook:
    """Owns the ladder and today's logs. Called from the engine loop
    (`on_scan`, `on_tick`, `eod`, `on_feed`); read by the UI via `snapshot()`."""

    def __init__(self, cfg: PaperConfig, log_dir: Path, day: date, strategy: str = "iof",
                 now: Callable[[], datetime] = datetime.now) -> None:
        self.cfg = cfg
        self.day = day
        self._now = now
        self.ladder = Ladder(cfg)
        self.dip = DipWatch()  # F-123: armed by a scan, fired by a tick
        self._lock = threading.Lock()
        d = f"{day:%Y%m%d}"
        day_dir = log_dir / d
        names = {
            "ladder": f"{strategy}_ladder_{d}.csv",
            "both_sides": f"{strategy}_both_sides_{d}.csv",
            "signals": f"{strategy}_signals_{d}.csv",
            "run": f"{strategy}_run_{d}.log",
            "trades": f"{strategy}_trades_{d}.csv",
        }
        self.paths = {k: day_dir / n for k, n in names.items()}
        _adopt_flat_logs(log_dir, self.paths, names)
        self.events: list[dict[str, Any]] = read_ladder_csv(self.paths["ladder"])
        self._ladder_csv = CsvLog(self.paths["ladder"], LADDER_COLUMNS)
        self._signals = CsvLog(self.paths["signals"], SIGNAL_COLUMNS)
        self._both = CsvLog(self.paths["both_sides"], BOTH_SIDES_COLUMNS)
        self.trade_stats: list[dict[str, Any]] = read_ladder_csv(self.paths["trades"])
        self._trades_csv = CsvLog(self.paths["trades"], TRADE_COLUMNS)
        self.run = RunLog(self.paths["run"])
        self.scans: list[dict[str, Any]] = []
        self.last_price: float | None = None
        self.last_price_at: datetime | None = None
        self.flattened = False
        self._feed_up: bool | None = None
        self._restore()
        self.run.write("paper session start", day=str(day), config=_cfg_json(cfg),
                       restored_open=self.ladder.is_open(), logs={k: str(p) for k, p in self.paths.items()})

    # -- restore ---------------------------------------------------------

    def _restore(self) -> None:
        trades = trades_from_events(self.events)
        if not trades or trades[-1].exit_event is not None:
            return
        t = trades[-1]
        sid = next((e.get("note", "").split("sid=", 1)[1].split()[0]
                    for e in reversed(self.events) if e.get("event") == "ENTRY" and "sid=" in e.get("note", "")), "")
        if t.avg_entry is None or t.strike is None or not sid:
            return
        opened = datetime.fromisoformat(self.events[-1]["ts_ist"]).replace(tzinfo=self._now().tzinfo)
        self.ladder.restore(t.side, t.strike, sid, t.total_lots, t.avg_entry, t.adds, opened)
        self.run.write("paper position restored from ladder log", side=t.side, strike=t.strike,
                       total_lots=t.total_lots, avg_entry=t.avg_entry, adds_used=t.adds)

    # -- drivers ---------------------------------------------------------

    def on_scan(self, slot: datetime, card: dict[str, Any], chain: dict[float, dict[str, Any]],
                step: float, timing: dict[str, Any] | None = None) -> str:
        """One 5m scan. Writes signals + both_sides; opens on ENTER. Returns the action taken."""
        with self._lock:
            side = card.get("chosen")
            verdict = card.get("verdict")
            strike = None
            leg = None
            if side in ("CE", "PE") and card.get("atm") is not None:
                strike = trade_strike(float(card["atm"]), step, side, self.cfg.strike_selection)
                leg = chain.get(strike, {}).get(side) if strike is not None else None
            ltp = round(leg.ltp, 2) if leg is not None and "ltp" not in leg.missing and leg.ltp > 0 else None
            self._signals.write(signal_row(slot, card))
            self._both.write(both_sides_row(slot, card, (strike, ltp) if verdict == "ENTER" else (None, None)))

            self.dip.disarm()  # a watch lives until the next scan (F-123)
            if verdict != "ENTER":
                armed, action = arm_from_scan(slot, card, strike, leg, position_open=self.ladder.is_open(),
                                              flattened=self.flattened, last_entry=self.cfg.last_entry)
                if armed is not None:
                    self.dip.arm(armed)
            elif self.ladder.is_open():
                action = "ENTER ignored -- position open"
            elif self.flattened:
                action = "ENTER ignored -- EOD flat done"
            elif slot.time() > self.cfg.last_entry:
                action = f"ENTER ignored -- no new entries after {self.cfg.last_entry:%H:%M}"
            elif strike is None:
                action = self._emit(refusal(slot, side or "", None, f"no trade strike for {self.cfg.strike_selection}"))
            elif leg is None or ltp is None:
                action = self._emit(refusal(slot, side, strike, "trade leg has no live LTP -- not opened"))
            elif not leg.security_id:
                action = self._emit(refusal(slot, side, strike, "no security id for the trade leg"))
            elif self._feed_up is False:
                action = self._emit(refusal(slot, side, strike, "tick feed down -- cannot watch the stop"))
            else:
                ev = self.ladder.open(self._now(), side, strike, leg.security_id, ltp)
                ev = _note(ev, f"{card.get('decision')} adj={_adj(card)} sid={leg.security_id}")
                action = self._emit(ev)
                self.last_price, self.last_price_at = ltp, ev.ts
            rec = {
                "slot": f"{slot:%H:%M}", "decision": card.get("decision"), "verdict": verdict,
                "chosen": side, "tier": card.get("tier"),
                "ce_adj": _side_adj(card, "CE"), "pe_adj": _side_adj(card, "PE"),
                "spread": card.get("spread"), "spot": card.get("spot"), "atm": card.get("atm"),
                "trade_strike": strike, "trade_ltp": ltp, "action": action,
                "reasons": " | ".join(card.get("reasons") or []),
            }
            self.scans.append(rec)
            self.run.write("scan", **rec, **(timing or {}))
            return action

    def on_tick(self, security_id: str, ts: datetime, price: float) -> LadderEvent | None:
        with self._lock:
            # LTP arrives as float32; premiums tick in 0.05, so paise recovers it.
            price = round(price, 2)
            trig = self.dip.on_tick(security_id, ts, price)
            if trig is not None and not self.ladder.is_open():
                return self._dip_entry(trig)
            if not self.ladder.is_open() or security_id != self.ladder.security_id:
                return None
            self.last_price, self.last_price_at = price, ts
            ev = self.ladder.on_price(ts, price)
            if ev is not None:
                self._emit(ev)
            return ev

    def on_feed(self, connected: bool) -> None:
        with self._lock:
            if self._feed_up is not None and connected != self._feed_up:
                self.run.write("tick feed " + ("restored" if connected else "lost"),
                               level="info" if connected else "warning", position_open=self.ladder.is_open())
                if not connected:
                    self.dip.clear_history()
                if not connected and self.ladder.is_open():
                    lad = self.ladder
                    self._emit(LadderEvent(self._now(), "GAP", lad.side, lad.strike, None, 0, lad.total_lots,
                                           lad.avg_entry, lad.target, lad.stop, lad.adds_used, None,
                                           "tick feed down -- touches may be missed until it reconnects"))
            self._feed_up = connected

    def eod(self, note: str = "EOD flat") -> LadderEvent | None:
        with self._lock:
            self.flattened = True
            self.dip.disarm()
            if not self.ladder.is_open():
                return None
            ts = self._now()
            if self.last_price is None or self.last_price_at is None:
                lad = self.ladder
                ev = LadderEvent(ts, "REFUSED", lad.side, lad.strike, None, lad.total_lots, lad.total_lots,
                                 lad.avg_entry, lad.target, lad.stop, lad.adds_used, None,
                                 f"{note}: no tick ever seen for the leg -- unpriced")
            else:
                closed = self.ladder.flatten(ts, self.last_price, f"{note}; last tick {self.last_price_at:%H:%M:%S}")
                assert closed is not None
                ev = closed
            self._emit(ev)
            return ev

    # -- read side -------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            lad = self.ladder
            pos = None
            if lad.is_open():
                pos = {
                    "side": lad.side, "strike": lad.strike, "security_id": lad.security_id,
                    "total_lots": lad.total_lots, "qty": lad.total_lots * self.cfg.lot_size,
                    "avg_entry": lad.avg_entry, "target": lad.target, "stop": lad.stop,
                    "adds_used": lad.adds_used, "ltp": self.last_price,
                    "ltp_at": self.last_price_at.isoformat() if self.last_price_at else None,
                    "unrealized": None if self.last_price is None else lad.unrealized(self.last_price),
                    "max_upside": round(lad.max_up, 2), "max_drawdown": round(lad.max_dd, 2),
                    "excursion_complete": lad.excursion_complete,
                }
            return {
                "position": pos,
                "events": list(self.events),
                "trades": trades_from_events(self.events),
                "trade_stats": list(self.trade_stats),
                "scans": list(self.scans),
                "paths": {k: str(p) for k, p in self.paths.items()},
                "cfg": _cfg_json(self.cfg),
                "flattened": self.flattened,
                "dip_watch": _armed_json(self.dip),
            }

    def close(self) -> None:
        for f in (self._ladder_csv, self._signals, self._both, self._trades_csv, self.run):
            f.close()

    # -- helpers ---------------------------------------------------------

    def _dip_entry(self, trig: Trigger) -> LadderEvent:
        """A dip-rule trigger (F-123): open at the tick's price, or refuse. One shot either way."""
        a = trig.armed
        self.dip.disarm()
        block = entry_block(trig.ts, flattened=self.flattened, last_entry=self.cfg.last_entry,
                            feed_up=self._feed_up)
        if block is not None:
            ev = refusal(trig.ts, a.side, a.strike, f"{trig.describe()} -- not opened: {block}")
        else:
            ev = _note(self.ladder.open(trig.ts, a.side, a.strike, a.sid, trig.price),
                       f"{trig.describe()} sid={a.sid}")
            self.last_price, self.last_price_at = trig.price, trig.ts
        self._emit(ev)
        return ev

    def _emit(self, ev: LadderEvent) -> str:
        row = ladder_row(ev)
        self._ladder_csv.write(row)
        self.events.append(dict(zip(LADDER_COLUMNS, row, strict=True)))
        if ev.event in CLOSING and ev.pnl_rupees is not None and self.ladder.last_closed is not None:
            self._write_trade_stats(ev, *self.ladder.last_closed)
        lvl = "warning" if ev.event in ("REFUSED", "GAP") else "info"
        fields = {k: v for k, v in asdict(ev).items() if k not in ("ts", "event")}
        self.run.write(f"ladder {ev.event.lower()}", level=lvl, book="tick", ladder_event=ev.event,
                       ts_ist=f"{ev.ts:%Y-%m-%d %H:%M:%S}", **fields)
        return ev.event if ev.event != "REFUSED" else f"REFUSED: {ev.note}"


    def _write_trade_stats(self, ev: LadderEvent, max_up: float, max_dd: float, complete: bool) -> None:
        t = trades_from_events(self.events)[-1]
        row = [t.no, t.entry_ts, f"{ev.ts:%Y-%m-%d %H:%M:%S}", t.side, "" if t.strike is None else int(t.strike),
               ev.lots, ev.adds_used, _blank(ev.avg_entry), ev.event, _blank(ev.price), _blank(ev.pnl_rupees),
               max_up, max_dd, int(complete)]
        self._trades_csv.write(row)
        self.trade_stats.append(dict(zip(TRADE_COLUMNS, row, strict=True)))
        self.run.write("trade closed", trade_no=t.no, pnl_rupees=ev.pnl_rupees, max_upside_rupees=max_up,
                       max_drawdown_rupees=max_dd, excursion_complete=complete)


def _adopt_flat_logs(log_dir: Path, paths: dict[str, Path], names: dict[str, str]) -> None:
    """Move today's pre-dated-folder files (`<log_dir>/<name>`) into the dated folder, so a
    restart on the day this layout shipped still restores an open position."""
    for key, dest in paths.items():
        flat = log_dir / names[key]
        if flat.is_file() and not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            flat.rename(dest)


def _note(ev: LadderEvent, note: str) -> LadderEvent:
    d = asdict(ev)
    d["note"] = note
    return LadderEvent(**d)


def _armed_json(dip: DipWatch) -> dict[str, Any] | None:
    a = dip.armed
    if a is None:
        return None
    return {"slot": f"{a.slot:%H:%M}", "side": a.side, "strike": a.strike, "sid": a.sid,
            "min_fall": a.min_fall, "lookback_s": a.lookback_s, "note": a.note}


def _side_adj(card: dict[str, Any], side: str) -> int | None:
    r = (card.get("sides") or {}).get(side)
    return None if r is None else r.adj


def _adj(card: dict[str, Any]) -> int | None:
    return _side_adj(card, card.get("chosen") or "")


def _cfg_json(cfg: PaperConfig) -> dict[str, Any]:
    return {k: (v.strftime("%H:%M") if isinstance(v, dtime) else v) for k, v in asdict(cfg).items()}
