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
* a scan whose verdict is **ENTER** -- only TAKE (live) cards when
  `ladder.entry_gate: live` (F-123), else TAKE or LOG-ONLY as the framework's
  ladder -- and that clears the feed guards (F-122) opens `lots` of the trade leg -- ATM offset by
  `ladder.strike_selection` (atm: the strike nearest spot; otm_1: CE one step above ATM, PE one below), the
  same leg the framework's ladder buys. An unusable leg is REFUSED, never a
  quiet fallback to ATM;
* **target = avg_entry + 3**, **stop = avg_entry - 8** (premium points);
* a stop hit **averages down**: the same lot count is added at the stop, the
  average is recomputed and both levels re-struck. At most 3 times. With
  `averaging: conditional` (F-123) the FIRST stop averages only for a T1 entry
  whose stop came > 60 s after entry; otherwise it closes the position;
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
import io
import json
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import Any

LADDER_COLUMNS = [
    "ts_ist", "event", "side", "strike", "price", "lots", "total_lots",
    "avg_entry", "target", "stop", "adds_used", "pnl_rupees", "note",
]

SIGNAL_COLUMNS = [
    "ts_ist", "index", "spot", "dte", "regime", "vix_chg", "pcr", "chosen_side", "tier",
    *(f"d{i}" for i in range(1, 13)),
    "raw", "cluster_disc", "adj", "weighted_adj", "ce_adj", "pe_adj", "verdict",
    "anti_traps", "live", "lots", "decision", "reasons",
    "cs", "cs_flags",  # F-123: confirmation score, shadow-logged on every scan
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
    # F-123: appended (readers key by name). Blank when no charge schedule is set.
    "charges_rupees", "net_pnl_rupees", "entry_tier", "entry_cs", "first_stop_secs",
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
    # -- F-123 (2026-11-17). Defaults reproduce the pre-F-123 book exactly; the
    #    operator's chosen values live in strategy_params.iof.ladder (stamped).
    # Which ENTER cards open a position: "enter" = any ENTER (TAKE or LOG-ONLY),
    # "live" = only cards the conviction gate / spread rule made live (TAKE).
    entry_gate: str = "enter"
    # At the FIRST stop: "always" = average down (the original ladder),
    # "never" = close at the stop, "conditional" = average only when the
    # entry tier is in `avg_tiers` AND the first stop came more than
    # `avg_min_secs` after the entry; otherwise close. Decided once: a ladder
    # that starts averaging runs all `max_adds` (1-2 add truncation lost most).
    averaging: str = "always"
    avg_min_secs: float = 60.0
    avg_tiers: tuple[str, ...] = ("T1",)
    # Optional confirmation-score window (shadow-logged on every scan either way).
    cs_min: int | None = None
    cs_max: int | None = None
    # Refuse a new entry when the index price is older than this (seconds) --
    # the dead-feed days of 20 Oct / 10 Nov traded on a frozen spot. None = off.
    max_spot_age_s: float | None = None
    # F-122: refuse an entry when the engine reports missing scoring inputs.
    refuse_input_gaps: bool = False
    # Refuse when the index price is identical (to the paisa) across this many
    # consecutive scans: NIFTY does not sit still for 5 minutes in market hours.
    # The REST chain keeps re-stamping a frozen price, so age alone misses it.
    max_frozen_scans: int | None = None
    # Charges for the net P&L column (F-125: rates to be confirmed by operator).
    # Rupees per order / fractions of premium turnover. None = net not computed.
    charges: dict[str, float] | None = None
    slippage_pts: float = 0.0  # per side, per fill, for the net column only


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


CHARGE_KEYS = ("brokerage_per_order", "stt_sell", "exchange", "sebi", "stamp_buy", "gst")


def net_pnl(cfg: PaperConfig, fills: list[tuple[float, int]], exit_price: float,
            total_lots: int) -> tuple[float, float] | None:
    """(charges, net P&L) in rupees for one closed position, or None when no
    charge schedule is configured. Pure. Each buy fill is one order, the exit
    one order; every fill pays `slippage_pts` against us. The gross
    `pnl_rupees` column is unchanged -- this is an additional, honest column."""
    ch = cfg.charges
    if not ch or not fills:
        return None
    missing = [k for k in CHARGE_KEYS if k not in ch]
    if missing:
        raise ValueError(f"charges missing {missing}")
    slip, size = cfg.slippage_pts, cfg.lot_size
    buy = sum((p + slip) * lots * size for p, lots in fills)
    sell = (exit_price - slip) * total_lots * size
    turnover = buy + sell
    brk = ch["brokerage_per_order"] * (len(fills) + 1)
    exch, sebi = ch["exchange"] * turnover, ch["sebi"] * turnover
    charges = brk + ch["stt_sell"] * sell + exch + sebi + ch["stamp_buy"] * buy + ch["gst"] * (brk + exch + sebi)
    return round(charges, 2), round(sell - buy - charges, 2)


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
        self.tier: str | None = None
        self.fills: list[tuple[float, int]] = []  # (price, lots) of every buy, for charges
        self._cost = 0.0
        self.max_up = 0.0
        self.max_dd = 0.0
        self.excursion_complete = True
        self.last_closed: tuple[float, float, bool] | None = None  # (max_up, max_dd, complete) of the last close
        self.last_net: tuple[float, float] | None = None  # (charges, net P&L) of the last close

    def is_open(self) -> bool:
        return self.total_lots > 0

    @property
    def target(self) -> float | None:
        return None if self.avg_entry is None else round(self.avg_entry + self.cfg.target_pts, 2)

    @property
    def stop(self) -> float | None:
        return None if self.avg_entry is None else round(self.avg_entry - self.cfg.stop_pts, 2)

    def open(self, ts: datetime, side: str, strike: float, sid: str, entry: float,
             tier: str | None = None) -> LadderEvent:
        if self.is_open():
            raise RuntimeError("ladder already open -- one position at a time")
        self.side, self.strike, self.security_id = side, strike, sid
        self.total_lots = self.cfg.lots
        self._cost = entry * self.cfg.lots
        self.avg_entry = round(entry, 2)
        self.adds_used = 0
        self.opened_at = ts
        self.tier = tier
        self.fills = [(entry, self.cfg.lots)]
        self.max_up = self.max_dd = 0.0
        self.excursion_complete = True
        return self._event(ts, "ENTRY", entry, self.cfg.lots)

    def restore(self, side: str, strike: float, sid: str, total_lots: int, avg: float,
                adds_used: int, opened_at: datetime, tier: str | None = None,
                fills: list[tuple[float, int]] | None = None) -> None:
        """Re-open a position recorded in today's ladder log (app restart).
        `opened_at` must be the ENTRY time: the averaging rule measures from it."""
        self.side, self.strike, self.security_id = side, strike, sid
        self.total_lots, self.avg_entry, self.adds_used = total_lots, avg, adds_used
        self._cost = avg * total_lots
        self.opened_at = opened_at
        self.tier = tier
        self.fills = list(fills) if fills else [(avg, total_lots)]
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
            if self.adds_used == 0:
                ok, why = self.may_average(ts)
                if not ok:
                    return self._close(ts, stop, "STOP", f"stop #1 -- averaging not allowed ({why}); {seen}")
            if self.adds_used < self.cfg.max_adds:
                return self._add(ts, stop, seen)
            return self._close(ts, stop, "STOP", f"stop #{self.cfg.max_adds + 1} -- ladder exhausted; {seen}")
        self._mark(price)
        return None

    def may_average(self, ts: datetime) -> tuple[bool, str]:
        """The averaging decision, taken once at the first stop (F-123).
        Unknown inputs (tier / entry time lost) refuse: no evidence, no add."""
        mode = self.cfg.averaging
        if mode == "always":
            return True, "always"
        if mode == "never" or self.cfg.max_adds <= 0:
            return False, "averaging off"
        if mode != "conditional":
            raise ValueError(f"unknown averaging mode {mode!r}")
        if self.tier not in self.cfg.avg_tiers:
            return False, f"tier {self.tier or 'unknown'} not in {'/'.join(self.cfg.avg_tiers)}"
        if self.opened_at is None:
            return False, "entry time unknown"
        secs = (ts - self.opened_at).total_seconds()
        if secs <= self.cfg.avg_min_secs:
            return False, f"first stop {secs:.0f}s after entry <= {self.cfg.avg_min_secs:g}s"
        return True, f"{self.tier}, first stop {secs:.0f}s after entry"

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
        self.fills.append((price, self.cfg.lots))
        self.total_lots += self.cfg.lots
        self.avg_entry = round(self._cost / self.total_lots, 2)
        self.adds_used += 1
        return self._event(ts, "ADD", price, self.cfg.lots,
                           note=f"average down {self.adds_used}/{self.cfg.max_adds}; {seen}")

    def _close(self, ts: datetime, price: float, event: str, note: str) -> LadderEvent:
        assert self.avg_entry is not None
        pnl = round((price - self.avg_entry) * self.total_lots * self.cfg.lot_size, 2)
        self.last_closed = (round(self.max_up, 2), round(self.max_dd, 2), self.excursion_complete)
        self.last_net = net_pnl(self.cfg, self.fills, price, self.total_lots)
        ev = LadderEvent(ts, event, self.side, self.strike, round(price, 2), self.total_lots, 0,
                         self.avg_entry, self.target, self.stop, self.adds_used, pnl, note)
        self.total_lots, self.avg_entry, self._cost, self.adds_used = 0, None, 0.0, 0
        self.opened_at, self.security_id, self.tier, self.fills = None, "", None, []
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
        _blank(card.get("cs")), "+".join(card.get("cs_flags") or []),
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
        if not fresh:
            _upgrade_header(path, columns)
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


def _upgrade_header(path: Path, columns: list[str]) -> None:
    """A day file started before F-123 APPENDED columns gets the longer header,
    so rows from both versions read under one header (older rows: blanks).
    Only the exact pre-F-123 headers are upgraded; anything else is left as it is."""
    legacy = _LEGACY_HEADERS.get(tuple(columns))
    if legacy is None:
        return
    text = path.read_text(encoding="utf-8")
    first, _, rest = text.partition("\n")
    if [c.strip() for c in next(csv.reader([first]), [])] != list(legacy):
        return
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\n").writerow(columns)
    path.write_text(buf.getvalue() + rest, encoding="utf-8")


_LEGACY_HEADERS: dict[tuple[str, ...], tuple[str, ...]] = {
    tuple(SIGNAL_COLUMNS): tuple(SIGNAL_COLUMNS[:-2]),
    tuple(TRADE_COLUMNS): tuple(TRADE_COLUMNS[:-5]),
}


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
        self._entry_cs: int | None = None
        self._last_spot: float | None = None
        self._frozen = 0  # consecutive scans with an identical index price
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
        # Everything from the last ENTRY on belongs to the open position.
        last_entry = max(i for i, e in enumerate(self.events) if e.get("event") == "ENTRY")
        mine = self.events[last_entry:]
        tz = self._now().tzinfo
        # Entry time for `opened`: the averaging rule measures the first stop from it.
        opened = datetime.fromisoformat(mine[0]["ts_ist"]).replace(tzinfo=tz)
        note = mine[0].get("note", "")
        tier = note.split("tier=", 1)[1].split()[0] if "tier=" in note else None
        cs = note.split("cs=", 1)[1].split()[0] if "cs=" in note else None
        self._entry_cs = None if cs in (None, "None") else int(cs)
        legs = [(_f(e.get("price")), _f(e.get("lots"))) for e in mine if e.get("event") in OPENING]
        # An unreadable fill is not priced at 0: fall back to the logged average
        # (cost basis exact; only the per-order brokerage count is lost).
        fills = None if any(p is None or n is None for p, n in legs) else [(p, int(n)) for p, n in legs]  # type: ignore[arg-type]
        self.ladder.restore(t.side, t.strike, sid, t.total_lots, t.avg_entry, t.adds, opened,
                            tier=None if tier in (None, "None") else tier, fills=fills)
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

            spot = card.get("spot")
            if spot is not None and spot == self._last_spot:
                self._frozen += 1
            else:
                self._frozen = 0  # a counter reset, not a coerced value
            self._last_spot = spot
            gate = self._gate(card, timing)
            if verdict != "ENTER":
                action = "no entry"
            elif gate:
                action = f"ENTER not taken -- {gate}"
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
                ev = self.ladder.open(self._now(), side, strike, leg.security_id, ltp, tier=card.get("tier"))
                ev = _note(ev, f"{card.get('decision')} adj={_adj(card)} tier={card.get('tier')} "
                               f"cs={card.get('cs')} sid={leg.security_id}")
                self._entry_cs = card.get("cs")
                action = self._emit(ev)
                self.last_price, self.last_price_at = ltp, ev.ts
            rec = {
                "slot": f"{slot:%H:%M}", "decision": card.get("decision"), "verdict": verdict,
                "chosen": side, "tier": card.get("tier"),
                "ce_adj": _side_adj(card, "CE"), "pe_adj": _side_adj(card, "PE"),
                "spread": card.get("spread"), "spot": card.get("spot"), "atm": card.get("atm"),
                "trade_strike": strike, "trade_ltp": ltp, "action": action, "cs": card.get("cs"),
                "reasons": " | ".join(card.get("reasons") or []),
            }
            self.scans.append(rec)
            self.run.write("scan", **rec, **(timing or {}))
            return action

    def _gate(self, card: dict[str, Any], timing: dict[str, Any] | None) -> str:
        """Why an ENTER card must not open (F-123), or "" when it may."""
        cfg = self.cfg
        if cfg.entry_gate == "live" and not card.get("live"):
            return f"{card.get('decision') or 'not live'} (entry gate: live only)"
        if cfg.entry_gate not in ("live", "enter"):
            raise ValueError(f"unknown entry_gate {cfg.entry_gate!r}")
        if cfg.cs_min is not None or cfg.cs_max is not None:
            cs = card.get("cs")
            lo = cfg.cs_min if cfg.cs_min is not None else -1
            hi = cfg.cs_max if cfg.cs_max is not None else 99
            if cs is None or not lo <= cs <= hi:
                return f"confirmation score {cs} outside {lo}-{hi}"
        if cfg.max_frozen_scans is not None and self._frozen >= cfg.max_frozen_scans:
            return f"index price unchanged for {self._frozen} scans ({self._last_spot}) -- feed frozen"
        gaps = (timing or {}).get("input_gaps")
        if cfg.refuse_input_gaps and gaps:
            return f"scoring inputs missing: {', '.join(gaps)}"
        if cfg.max_spot_age_s is not None:
            age = (timing or {}).get("spot_age_s")
            if age is None:
                return "index price age unknown -- feed state cannot be confirmed"
            if age > cfg.max_spot_age_s:
                return f"index price {age:.0f}s old > {cfg.max_spot_age_s:g}s -- feed stale"
        return ""

    def on_tick(self, security_id: str, ts: datetime, price: float) -> LadderEvent | None:
        with self._lock:
            if not self.ladder.is_open() or security_id != self.ladder.security_id:
                return None
            # LTP arrives as float32; premiums tick in 0.05, so paise recovers it.
            price = round(price, 2)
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
                if not connected and self.ladder.is_open():
                    lad = self.ladder
                    self._emit(LadderEvent(self._now(), "GAP", lad.side, lad.strike, None, 0, lad.total_lots,
                                           lad.avg_entry, lad.target, lad.stop, lad.adds_used, None,
                                           "tick feed down -- touches may be missed until it reconnects"))
            self._feed_up = connected

    def eod(self, note: str = "EOD flat") -> LadderEvent | None:
        with self._lock:
            self.flattened = True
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
            }

    def close(self) -> None:
        for f in (self._ladder_csv, self._signals, self._both, self._trades_csv, self.run):
            f.close()

    # -- helpers ---------------------------------------------------------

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
        net = self.ladder.last_net
        mine = self.events[max(i for i, e in enumerate(self.events) if e.get("event") == "ENTRY"):]
        entry_note = mine[0].get("note", "")
        tier = entry_note.split("tier=", 1)[1].split()[0] if "tier=" in entry_note else ""
        stop1 = next((e for e in mine[1:] if e.get("event") in ("ADD", "STOP")), None)
        secs = "" if stop1 is None else int((datetime.fromisoformat(stop1["ts_ist"])
                                             - datetime.fromisoformat(mine[0]["ts_ist"])).total_seconds())
        row = [t.no, t.entry_ts, f"{ev.ts:%Y-%m-%d %H:%M:%S}", t.side, "" if t.strike is None else int(t.strike),
               ev.lots, ev.adds_used, _blank(ev.avg_entry), ev.event, _blank(ev.price), _blank(ev.pnl_rupees),
               max_up, max_dd, int(complete),
               "" if net is None else net[0], "" if net is None else net[1],
               "" if tier == "None" else tier, _blank(self._entry_cs), secs]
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


def _side_adj(card: dict[str, Any], side: str) -> int | None:
    r = (card.get("sides") or {}).get(side)
    return None if r is None else r.adj


def _adj(card: dict[str, Any]) -> int | None:
    return _side_adj(card, card.get("chosen") or "")


def _cfg_json(cfg: PaperConfig) -> dict[str, Any]:
    return {k: (v.strftime("%H:%M") if isinstance(v, dtime) else v) for k, v in asdict(cfg).items()}
