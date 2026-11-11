"""The hold book -- a second paper execution on the ladder's ENTER scans (F-126, operator 2026-11-11).

Why (F-125): after an ENTER scan NIFTY keeps moving the chosen way for up to an hour, while the
ladder takes +3 premium within minutes and averages losers. This book tests the other shape, beside
the UNCHANGED ladder, with fills a real account would get:

* entry: the same ENTER scans and the same leg as the ladder (`ladder.strike_selection`),
  BOUGHT AT THE ASK of the leg at the scan; no ask -> REFUSED (a price is never invented);
* no averaging, one position at a time (an ENTER while open is ignored);
* stop: the first tick whose BID <= entry_ask - stop_pts -> sold at that BID (a gap is paid);
* time exit: the first tick at/after entry + hold_minutes -> sold at that tick's BID;
* EOD: still open at eod_flat -> sold at the last BID seen (none seen -> REFUSED, unpriced);
* no new entry after last_entry. Ticks without a bid/ask (ticker packets) only update the LTP.

Every closed trade records P&L at bid/ask (`pnl_rupees`), what an LTP fill would have shown
(`pnl_ltp_rupees`), and statutory charges without slippage (`charges_rupees`: brokerage, STT,
txn, SEBI, stamp, GST) so `net_rupees` is what an account would have kept.

Paper only: simulated fills, no broker. Logs: `<log_dir>/<YYYYMMDD>/hold/iof_hold_*`.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import Any

from .paper import CsvLog, RunLog, read_ladder_csv, trade_strike

EVENT_COLUMNS = ["ts_ist", "event", "side", "strike", "price", "ltp", "bid", "ask", "lots", "entry",
                 "stop", "deadline", "pnl_rupees", "pnl_ltp_rupees", "charges_rupees", "net_rupees", "note"]
TRADE_COLUMNS = ["trade_no", "entry_ts", "exit_ts", "side", "strike", "lots", "adj", "entry_ask", "entry_ltp",
                 "exit_event", "exit_bid", "exit_ltp", "pnl_rupees", "pnl_ltp_rupees", "charges_rupees",
                 "net_rupees", "max_bid", "min_bid"]
CLOSING = ("STOP", "TIME", "EOD")


@dataclass(frozen=True)
class HoldConfig:
    lots: int
    lot_size: int
    stop_pts: float = 8.0
    hold_minutes: float = 120.0
    strike_selection: str = "atm"
    last_entry: dtime = dtime(15, 15)
    eod_flat: dtime = dtime(15, 25)


def charges(entry: float, exit_: float, qty: int) -> float:
    """Statutory + broker charges for one long-option round trip, no slippage (NSE / Dhan, 2025-26)."""
    brok = 40.0
    stt = 0.001 * exit_ * qty
    txn = 0.0003503 * (entry + exit_) * qty
    sebi = 1e-6 * (entry + exit_) * qty
    stamp = 0.00003 * entry * qty
    gst = 0.18 * (brok + txn + sebi)
    return round(brok + stt + txn + sebi + stamp + gst, 2)


@dataclass
class Position:
    side: str
    strike: float
    sid: str
    lots: int
    entry_ask: float
    entry_ltp: float | None
    opened: datetime
    deadline: datetime
    stop: float
    adj: int | None = None
    max_bid: float | None = None
    min_bid: float | None = None


@dataclass(frozen=True)
class HoldEvent:
    ts: datetime
    event: str  # ENTRY | STOP | TIME | EOD | REFUSED | GAP
    side: str
    strike: float | None
    price: float | None
    ltp: float | None = None
    bid: float | None = None
    ask: float | None = None
    lots: int = 0
    entry: float | None = None
    stop: float | None = None
    deadline: datetime | None = None
    pnl_rupees: float | None = None
    pnl_ltp_rupees: float | None = None
    charges_rupees: float | None = None
    net_rupees: float | None = None
    note: str = ""


def _px(v: Any) -> float | None:
    """A quote is a price only if present and positive; anything else is absent (None)."""
    if v is None:
        return None
    f = float(v)
    return round(f, 2) if f > 0 else None


class HoldBook:
    """Same driver surface as `paper.PaperBook` (on_scan / on_tick / on_feed / eod / snapshot)."""

    def __init__(self, cfg: HoldConfig, log_dir: Path, day: date, strategy: str = "iof",
                 now: Callable[[], datetime] = datetime.now) -> None:
        self.cfg = cfg
        self.day = day
        self._now = now
        self._lock = threading.Lock()
        d = f"{day:%Y%m%d}"
        sub = log_dir / d / "hold"  # own subfolder: the Analysis screen never mistakes these for ladder files
        self.paths = {"events": sub / f"{strategy}_hold_events_{d}.csv",
                      "trades": sub / f"{strategy}_hold_trades_{d}.csv",
                      "run": sub / f"{strategy}_hold_run_{d}.log"}
        self.events: list[dict[str, Any]] = read_ladder_csv(self.paths["events"])
        self.trades: list[dict[str, Any]] = read_ladder_csv(self.paths["trades"])
        self._events_csv = CsvLog(self.paths["events"], EVENT_COLUMNS)
        self._trades_csv = CsvLog(self.paths["trades"], TRADE_COLUMNS)
        self.run = RunLog(self.paths["run"])
        self.pos: Position | None = None
        self.scans: list[dict[str, Any]] = []
        self.flattened = False
        self._feed_up: bool | None = None
        self.last_ltp: float | None = None
        self.last_bid: float | None = None
        self.last_quote_at: datetime | None = None
        self._restore()
        self.run.write("hold session start", day=str(day), config=_cfg_json(cfg), restored_open=self.pos is not None,
                       logs={k: str(p) for k, p in self.paths.items()})

    # -- the ladder's executor contract ------------------------------------

    @property
    def is_open(self) -> bool:
        return self.pos is not None

    def held_sids(self) -> list[str]:
        return [self.pos.sid] if self.pos is not None else []

    def on_scan(self, slot: datetime, card: dict[str, Any], chain: dict[float, dict[str, Any]],
                step: float, timing: dict[str, Any] | None = None) -> str:
        with self._lock:
            side, verdict = card.get("chosen"), card.get("verdict")
            adj = _adj(card)
            if verdict != "ENTER" or side not in ("CE", "PE"):
                action = "no entry"
            elif self.pos is not None:
                action = "ENTER ignored -- position open"
            elif self.flattened:
                action = "ENTER ignored -- EOD flat done"
            elif slot.time() > self.cfg.last_entry:
                action = f"ENTER ignored -- no new entries after {self.cfg.last_entry:%H:%M}"
            else:
                action = self._open(slot, side, card, chain, step, adj)
            rec = {"slot": f"{slot:%H:%M}", "verdict": verdict, "chosen": side, "adj": adj, "action": action}
            self.scans.append(rec)
            self.run.write("scan", **rec, **(timing or {}))
            return action

    def on_tick(self, sid: str, ts: datetime, ltp: float, bid: float | None = None,
                ask: float | None = None) -> HoldEvent | None:
        with self._lock:
            p = self.pos
            if p is None or sid != p.sid:
                return None
            self.last_ltp = _px(ltp) or self.last_ltp
            b = _px(bid)
            if b is None:
                return None  # no bid on this packet: nothing can be sold at it
            self.last_bid, self.last_quote_at = b, ts
            p.max_bid = b if p.max_bid is None else max(p.max_bid, b)
            p.min_bid = b if p.min_bid is None else min(p.min_bid, b)
            if b <= p.stop:
                return self._close(ts, "STOP", b, f"bid {b:.2f} <= stop {p.stop:.2f}")
            if ts >= p.deadline:
                return self._close(ts, "TIME", b, f"held {self.cfg.hold_minutes:g} min")
            return None

    def on_feed(self, connected: bool) -> None:
        with self._lock:
            if self._feed_up is not None and connected != self._feed_up:
                self.run.write("tick feed " + ("restored" if connected else "lost"),
                               level="info" if connected else "warning", position_open=self.pos is not None)
                if not connected and self.pos is not None:
                    p = self.pos
                    self._emit(HoldEvent(self._now(), "GAP", p.side, p.strike, None, lots=p.lots, entry=p.entry_ask,
                                         stop=p.stop, deadline=p.deadline,
                                         note="tick feed down -- the stop/time exit cannot be watched until it reconnects"))
            self._feed_up = connected

    def eod(self, note: str = "EOD flat") -> HoldEvent | None:
        with self._lock:
            self.flattened = True
            if self.pos is None:
                return None
            if self.last_bid is None or self.last_quote_at is None:
                p = self.pos
                ev = HoldEvent(self._now(), "REFUSED", p.side, p.strike, None, lots=p.lots, entry=p.entry_ask,
                               note=f"{note}: no bid ever seen for the leg -- unpriced")
                self._emit(ev)
                return ev
            return self._close(self._now(), "EOD", self.last_bid, f"{note}; last bid {self.last_quote_at:%H:%M:%S}")

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            p = self.pos
            pos = None
            if p is not None:
                qty = p.lots * self.cfg.lot_size
                pos = {"side": p.side, "strike": p.strike, "security_id": p.sid, "lots": p.lots, "qty": qty,
                       "entry_ask": p.entry_ask, "stop": p.stop, "deadline": p.deadline.isoformat(),
                       "bid": self.last_bid, "ltp": self.last_ltp,
                       "quote_at": self.last_quote_at.isoformat() if self.last_quote_at else None,
                       "unrealized": None if self.last_bid is None else round((self.last_bid - p.entry_ask) * qty, 2)}
            return {"position": pos, "events": list(self.events), "trades": list(self.trades),
                    "scans": list(self.scans), "paths": {k: str(v) for k, v in self.paths.items()},
                    "cfg": _cfg_json(self.cfg), "flattened": self.flattened}

    def close(self) -> None:
        for f in (self._events_csv, self._trades_csv, self.run):
            f.close()

    # -- internals ---------------------------------------------------------

    def _open(self, slot: datetime, side: str, card: dict[str, Any], chain: dict[float, dict[str, Any]],
              step: float, adj: int | None) -> str:
        atm = card.get("atm")
        strike = None if atm is None else trade_strike(float(atm), step, side, self.cfg.strike_selection)
        leg = chain.get(strike, {}).get(side) if strike is not None else None
        if strike is None:
            return self._refuse(slot, side, None, f"no trade strike for {self.cfg.strike_selection}")
        if leg is None:
            return self._refuse(slot, side, strike, "trade leg not in the chain")
        ask = None if "ask" in leg.missing else _px(leg.ask)
        if ask is None:
            return self._refuse(slot, side, strike, "trade leg has no ask -- not bought")
        if not leg.security_id:
            return self._refuse(slot, side, strike, "no security id for the trade leg")
        if self._feed_up is False:
            return self._refuse(slot, side, strike, "tick feed down -- cannot watch the exit")
        ts = self._now()
        ltp = None if "ltp" in leg.missing else _px(leg.ltp)
        self.pos = Position(side, strike, leg.security_id, self.cfg.lots, ask, ltp, ts,
                            ts + timedelta(minutes=self.cfg.hold_minutes), round(ask - self.cfg.stop_pts, 2), adj)
        self.last_ltp, self.last_bid, self.last_quote_at = ltp, _px(leg.bid), ts
        p = self.pos
        ev = HoldEvent(ts, "ENTRY", side, strike, ask, ltp=ltp, bid=self.last_bid, ask=ask, lots=p.lots,
                       entry=ask, stop=p.stop, deadline=p.deadline,
                       note=f"{card.get('decision')} adj={adj} sid={leg.security_id}")
        self._emit(ev)
        return "ENTRY"

    def _refuse(self, ts: datetime, side: str, strike: float | None, note: str) -> str:
        self._emit(HoldEvent(ts, "REFUSED", side, strike, None, note=note))
        return f"REFUSED: {note}"

    def _close(self, ts: datetime, event: str, bid: float, note: str) -> HoldEvent:
        p = self.pos
        assert p is not None
        qty = p.lots * self.cfg.lot_size
        pnl = round((bid - p.entry_ask) * qty, 2)
        pnl_ltp = None
        if p.entry_ltp is not None and self.last_ltp is not None:
            pnl_ltp = round((self.last_ltp - p.entry_ltp) * qty, 2)
        ch = charges(p.entry_ask, bid, qty)
        ev = HoldEvent(ts, event, p.side, p.strike, bid, ltp=self.last_ltp, bid=bid, lots=p.lots, entry=p.entry_ask,
                       stop=p.stop, deadline=p.deadline, pnl_rupees=pnl, pnl_ltp_rupees=pnl_ltp,
                       charges_rupees=ch, net_rupees=round(pnl - ch, 2), note=note)
        self._emit(ev)
        row = [len(self.trades) + 1, f"{p.opened:%Y-%m-%d %H:%M:%S}", f"{ts:%Y-%m-%d %H:%M:%S}", p.side, int(p.strike),
               p.lots, _b(p.adj), p.entry_ask, _b(p.entry_ltp), event, bid, _b(self.last_ltp), pnl, _b(pnl_ltp),
               ch, round(pnl - ch, 2), _b(p.max_bid), _b(p.min_bid)]
        self._trades_csv.write(row)
        self.trades.append(dict(zip(TRADE_COLUMNS, row, strict=True)))
        self.run.write("trade closed", exit_event=event, pnl_rupees=pnl, pnl_ltp_rupees=pnl_ltp, net_rupees=round(pnl - ch, 2))
        self.pos = None
        return ev

    def _emit(self, ev: HoldEvent) -> None:
        row = [f"{ev.ts:%Y-%m-%d %H:%M:%S}", ev.event, ev.side, "" if ev.strike is None else int(ev.strike),
               _b(ev.price), _b(ev.ltp), _b(ev.bid), _b(ev.ask), ev.lots, _b(ev.entry), _b(ev.stop),
               "" if ev.deadline is None else f"{ev.deadline:%Y-%m-%d %H:%M:%S}", _b(ev.pnl_rupees),
               _b(ev.pnl_ltp_rupees), _b(ev.charges_rupees), _b(ev.net_rupees), ev.note]
        self._events_csv.write(row)
        self.events.append(dict(zip(EVENT_COLUMNS, row, strict=True)))
        lvl = "warning" if ev.event in ("REFUSED", "GAP") else "info"
        fields = {k: v for k, v in asdict(ev).items() if k not in ("ts", "event", "deadline")}
        self.run.write(f"hold {ev.event.lower()}", level=lvl, ts_ist=f"{ev.ts:%Y-%m-%d %H:%M:%S}", **fields)

    def _restore(self) -> None:
        """Rebuild an open position from today's events after a restart (ENTRY with no close after it)."""
        last_entry = None
        for e in self.events:
            if e.get("event") == "ENTRY":
                last_entry = e
            elif e.get("event") in CLOSING:
                last_entry = None
        if last_entry is None:
            return
        note = str(last_entry.get("note", ""))
        sid = note.split("sid=", 1)[1].split()[0] if "sid=" in note else ""
        try:
            entry = float(last_entry["entry"])
            stop = float(last_entry["stop"])
            strike = float(last_entry["strike"])
            lots = int(float(last_entry["lots"]))
            tz = self._now().tzinfo
            opened = datetime.fromisoformat(str(last_entry["ts_ist"])).replace(tzinfo=tz)
            deadline = datetime.fromisoformat(str(last_entry["deadline"])).replace(tzinfo=tz)
        except (KeyError, ValueError):
            self.run.write("hold restore failed -- open ENTRY row unreadable", level="warning", row=last_entry)
            return
        if not sid:
            return
        ltp = _px(last_entry.get("ltp") or None)
        adj_s = note.split("adj=", 1)[1].split()[0] if "adj=" in note else ""
        adj = int(adj_s) if adj_s.lstrip("-").isdigit() else None
        self.pos = Position(str(last_entry["side"]), strike, sid, lots, entry, ltp, opened, deadline, stop, adj)
        self.run.write("hold position restored", side=self.pos.side, strike=strike, entry=entry)


def _b(v: Any) -> Any:
    return "" if v is None else v


def _adj(card: dict[str, Any]) -> int | None:
    r = (card.get("sides") or {}).get(card.get("chosen") or "")
    return None if r is None else r.adj


def _cfg_json(cfg: HoldConfig) -> dict[str, Any]:
    d = asdict(cfg)
    return {k: (v.strftime("%H:%M") if isinstance(v, dtime) else v) for k, v in d.items()}
