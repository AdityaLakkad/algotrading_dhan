"""OBD paper book v0.8.0 -- real-quote paper execution, files, cards, report (F-126).

PAPER / LOG-ONLY. A second, independent paper book: it reads the IOF card
(each side's numeric `adj`, D9 flag and D11) and the monitor's live top-of-book
store, and writes ONLY its own files in the day folder:

  iof_obd_signals_<date>.csv  one row per evaluated scan (PAPER TRADE / SHADOW / NO SIGNAL)
  iof_obd_trades_<date>.csv   one row per finished position (TRADED / SHADOW_* / BASELINE)
  iof_obd_events_<date>.csv   SIGNAL, SLICE, ENTRY, TARGET, SL, TIME, EOD, NO_FILL, UNRESOLVED,
                              RECOVERED_*, HALT, DAILY_STOP, DAY_CARD
  iof_obd_ticks_<date>.csv    10-second bid/ask/ltp path (IN_TRADE / POST_EXIT / SHADOW)
  <log_dir>/iof_obd_state.json  open positions, daily counters, sequential score

Every price is a live quote of the leg (bid / ask / qty, with its age). Entries
fill at the ASK in slices of at most `max_ask_qty_frac` of the displayed ask
quantity; targets fill AT the target when the bid reaches it; every other exit
fills at the bid that crossed. Nothing is derived from spot; nothing is assumed.
"""

from __future__ import annotations

import csv
import json
import os
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import floor
from pathlib import Path
from typing import Any

from . import obd, obd_stats
from .paper import PaperConfig, net_pnl

TRADED = "TRADED"
BASELINE = "BASELINE"
SHADOW_BOOKS = ("SHADOW_CONFIRM", "SHADOW_TREND", "SHADOW_OUTSIDE_WINDOW", "SHADOW_EXPIRY_DAY")
UNDEFINED_TAGS = ("spot_chg_15m", "spot_chg_30m", "range_pos", "gap_open_pct", "spread_chg_3",
                  "episode_id", "episode_scan_no")  # F-126: no definition supplied -> left blank

SIGNAL_COLS = [
    "ts_ist", "stamp", "index", "verdict", "reason", "bear_side", "entry_side", "atm_strike", "score_ce",
    "score_pe", "rev_gap", "gap8", "d9_ce", "d9_pe", "d11_ce", "d11_pe", "bear_d11", "dte", "regime", "spot",
    "vix_chg", "core_verdict", "ce_hard_skips", "pe_hard_skips", *UNDEFINED_TAGS,
    "sig_bid", "sig_ask", "sig_ltp", "sig_bid_qty", "sig_ask_qty", "feed_codes",
    "lots", "trade_id", "card",
]
EVENT_COLS = ["ts_ist", "trade_id", "event", "price", "bid", "ask", "units", "note"]
TICK_COLS = ["ts_ist", "trade_id", "side", "strike", "bid", "ask", "ltp", "spot", "phase"]


def trade_cols(p: Mapping[str, Any]) -> list[str]:
    reach = [_reach_col(x) for x in p["reach_points"]]
    variants = [c for n in p["shadow_exits"] for c in (f"{n}_reason", f"{n}_net_pts")]
    return ["trade_id", "stamp", "book", "side", "strike", "expiry", "security_id", "lots", "units", "sig_ts",
            "entry_ts", "fill_delay_sec", "entry_px", "entry_bid", "entry_ask", "target_px", "stop_px", "exit_ts",
            "exit_px", "exit_reason", "trigger_bid", "stop_slippage_pts", "held_sec", "gross_pts", "cost_pts",
            "net_pts", "net_rupees", "mfe_pts", "mae_pts", *reach, *variants, "fill_slices", "card"]


def _reach_col(pt: float) -> str:
    return f"sec_to_plus{pt:g}".replace(".", "_")


@dataclass(frozen=True, slots=True)
class Quote:
    """Top of book for one leg, from the monitor's store. `age_s` = seconds
    since the bid/ask were received; `recv` identifies the quote (a new quote
    has a new value) so one displayed quantity is never sliced twice."""

    security_id: str
    bid: float | None
    ask: float | None
    ltp: float | None
    bid_qty: float | None
    ask_qty: float | None
    age_s: float
    recv: float


QuoteFn = Callable[[float, str], "Quote | None"]
SpotFn = Callable[[], "float | None"]


def _iso(t: datetime | None) -> str:
    return "" if t is None else t.strftime("%Y-%m-%d %H:%M:%S")


def _r2(x: float | None) -> float | None:
    return None if x is None else round(x, 2)


class CsvAppend:
    """Append-only CSV; header written once. Never rewrites a row."""

    def __init__(self, path: Path, cols: list[str]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fresh = not path.exists() or path.stat().st_size == 0
        self.path, self.cols = path, cols
        self._fh = path.open("a", newline="", encoding="utf-8")
        self._w = csv.writer(self._fh)
        if fresh:
            self._w.writerow(cols)
            self._fh.flush()

    def write(self, row: Mapping[str, Any]) -> None:
        self._w.writerow(["" if row.get(c) is None else row.get(c) for c in self.cols])
        self._fh.flush()

    def close(self) -> None:
        self._fh.close()


class Tracked:
    """One position in any book. `row` becomes its trades-file row when it is
    finished (main exit + every variant closed + recording over)."""

    def __init__(self, book: str, row: dict[str, Any], signal_ask: float, target_units: int,
                 sig_at: datetime) -> None:
        self.book, self.row, self.sig_at = book, row, sig_at
        self.signal_ask, self.target_units = signal_ask, target_units
        self.status = "PENDING"  # PENDING -> OPEN -> EXITED -> DONE
        self.slices: list[tuple[float, int]] = []
        self.pos: obd.Position | None = None
        self.variants: dict[str, obd.Variant] = {}
        self.last_recv = -1.0
        self.last_poll: datetime | None = None
        self.last_sample: datetime | None = None
        self.exit_at: datetime | None = None
        self.recovering = False

    @property
    def side(self) -> str:
        return self.row["side"]

    @property
    def strike(self) -> float:
        return float(self.row["strike"])

    def to_state(self) -> dict[str, Any]:
        return {"book": self.book, "row": self.row, "signal_ask": self.signal_ask, "target_units": self.target_units,
                "sig_at": self.sig_at.isoformat(),
                "status": self.status, "slices": self.slices,
                "pos": None if self.pos is None else self.pos.to_state(),
                "variants": {n: v.to_state() for n, v in self.variants.items()},
                "exit_at": None if self.exit_at is None else self.exit_at.isoformat()}

    @classmethod
    def from_state(cls, st: Mapping[str, Any], p: Mapping[str, Any]) -> Tracked:
        t = cls(st["book"], dict(st["row"]), float(st["signal_ask"]), int(st["target_units"]),
                datetime.fromisoformat(st["sig_at"]))
        t.status, t.slices = st["status"], [tuple(x) for x in st["slices"]]  # type: ignore[misc]
        if st["pos"] is not None:
            t.pos = obd.Position.from_state(p, st["pos"])
            t.variants = {n: obd.Variant.from_state(p["shadow_exits"][n], p, t.pos.units, v)
                          for n, v in st["variants"].items()}
        t.exit_at = None if st["exit_at"] is None else datetime.fromisoformat(st["exit_at"])
        return t


class ObdBook:
    """One index. Called from the engine thread only; the UI reads `snapshot()`
    and the files."""

    def __init__(self, params: Mapping[str, Any], log_dir: Path, index: str, lot_size: int, day: date,
                 quotes: QuoteFn, spot: SpotFn) -> None:
        self.p = dict(params)
        self.stamp = obd.stamp(self.p)
        self.index, self.lot_size, self.day = index, int(lot_size), day
        self.log_dir, self.quotes, self.spot = log_dir, quotes, spot
        d = f"{day:%Y%m%d}"
        folder = log_dir / d
        self.paths = {k: folder / f"iof_obd_{k}_{d}.csv" for k in ("signals", "trades", "events", "ticks")}
        self.state_path = log_dir / "iof_obd_state.json"
        self.f_signals = CsvAppend(self.paths["signals"], SIGNAL_COLS)
        self.f_trades = CsvAppend(self.paths["trades"], trade_cols(self.p))
        self.f_events = CsvAppend(self.paths["events"], EVENT_COLS)
        self.f_ticks = CsvAppend(self.paths["ticks"], TICK_COLS)
        self.w, self.l, self.accept_at, self.halt_at = obd_stats.sprt_constants(self.p)
        self.open: list[Tracked] = []
        self.trades_today = 0
        self.stopped_out_today = False
        self.seq_score = 0.0
        self.halted = False
        self.counter = 0
        self.prev_spot: float | None = None
        self.last_codes: list[str] = []
        self.cards: list[dict[str, str]] = []  # today's cards for the page
        self.day_card_done = False
        self.closed_traded = self._load_closed_traded()
        self._restore()

    # -- public ----------------------------------------------------------

    def held_legs(self) -> set[tuple[float, str]]:
        return {(t.strike, t.side) for t in self.open}

    def in_window(self, t: datetime) -> bool:
        return self.p["first_eval"] <= t.time() <= self.p["last_eval"]

    def traded_open(self) -> Tracked | None:
        return next((t for t in self.open if t.book == TRADED and t.status in ("PENDING", "OPEN")), None)

    def on_scan(self, slot: datetime, card: Mapping[str, Any], view: Any) -> dict[str, Any]:
        """One evaluation: always exactly one signals row."""
        p, now = self.p, view.now
        sides = card.get("sides") or {}
        ce, pe = sides.get("CE"), sides.get("PE")
        spot = card.get("spot")
        row: dict[str, Any] = {
            "ts_ist": _iso(now), "stamp": self.stamp, "index": self.index, "verdict": "NO SIGNAL",
            "atm_strike": view.atm, "dte": view.dte, "regime": card.get("regime"), "spot": spot,
            "vix_chg": card.get("vix_chg"), "core_verdict": card.get("verdict"),
            "ce_hard_skips": "" if ce is None else ",".join(ce.vetoes),
            "pe_hard_skips": "" if pe is None else ",".join(pe.vetoes), "lots": p["lots"],
        }
        if ce is not None and pe is not None:
            row.update(score_ce=ce.adj, score_pe=pe.adj, d9_ce=ce.scores["d9"], d9_pe=pe.scores["d9"],
                       d11_ce=ce.scores["d11"], d11_pe=pe.scores["d11"])
        codes = self._feed_codes(card, ce, pe, view)
        self.last_codes = codes
        row["feed_codes"] = ";".join(codes)
        if not p["enabled"]:
            return self._signal(row, "ENGINE_DISABLED", f"OBD {now:%H:%M}  {self.index}  disabled")
        if codes:
            return self._signal(row, codes[0], self._no_line(now, codes[0], row))
        is_exp = view.dte == 0
        if p["track_baseline"] and self._eligible(now, is_exp):
            for s in ("CE", "PE"):
                self._start(BASELINE, now, view, s, None)
        trig = obd.check_trigger(obd.BEAR_FLAG in ce.vetoes, obd.BEAR_FLAG in pe.vetoes, float(ce.adj),
                                 float(pe.adj), ce.scores["d11"], pe.scores["d11"], now, is_exp, self.trades_today,
                                 self.traded_open() is not None, self.stopped_out_today, p)
        row.update(bear_side=trig["bear"], entry_side=trig["entry"], rev_gap=trig["rev_gap"],
                   gap8=None if trig["gap8"] is None else int(trig["gap8"]), bear_d11=trig.get("bear_d11"))
        if not trig["ok"] and not trig["shadow"]:
            return self._signal(row, trig["reason"], self._no_line(now, trig["reason"], row))
        q = self.quotes(view.atm, trig["entry"])
        if q is None or not q.bid or not q.ask or q.bid <= 0 or q.ask <= 0:
            return self._signal(row, "COULD_NOT_READ_QUOTE",
                                f"OBD {now:%H:%M}  {self.index}  COULD NOT READ quote {trig['entry']} {view.atm:g}")
        row.update(sig_bid=q.bid, sig_ask=q.ask, sig_ltp=q.ltp, sig_bid_qty=q.bid_qty, sig_ask_qty=q.ask_qty)
        if q.age_s > p["quote_max_age_sec"]:
            row["feed_codes"] = "QUOTE_STALE"
            return self._signal(row, "QUOTE_STALE", f"OBD {now:%H:%M}  {self.index}  QUOTE_STALE ({q.age_s:.0f}s)")
        if trig["shadow"]:
            row["verdict"] = "SHADOW"
            if p["track_shadow"]:
                row["trade_id"] = self._start(trig["reason"], now, view, trig["entry"], q)
            return self._signal(row, trig["reason"], self._shadow_line(now, trig, row, view))
        if self.halted:
            return self._signal(row, "HALTED", f"OBD HALTED — review required (sequential score {self.seq_score:+.2f})")
        if q.ask < p["min_entry_premium"]:
            return self._signal(row, "PREMIUM_TOO_LOW", self._no_line(now, "PREMIUM_TOO_LOW", row))
        row["verdict"] = "PAPER TRADE"
        if p["dry_run"]:
            return self._signal(row, "DRY_RUN", self._entry_card(now, trig, row, view, q, dry=True))
        tid = self._start(TRADED, now, view, trig["entry"], q)
        row["trade_id"] = tid
        return self._signal(row, "OK", self._entry_card(now, trig, row, view, q, dry=False))

    def on_tick(self, strike: float, side: str, now: datetime) -> None:
        """A tick of a leg: drives TRADED positions on it (shadows ride the 10 s path)."""
        for t in [t for t in self.open if t.book == TRADED and (t.strike, t.side) == (strike, side)]:
            self._drive(t, now)
        self._save()

    def on_timer(self, now: datetime) -> None:
        """Every engine loop pass: polls, path samples, windows, unresolved, day card."""
        p = self.p
        for t in list(self.open):
            if t.book == TRADED and (t.last_poll is None or (now - t.last_poll).total_seconds() >= p["quote_poll_sec"]):
                t.last_poll = now
                self._drive(t, now)
            if t.last_sample is None or (now - t.last_sample).total_seconds() >= p["path_sample_sec"]:
                t.last_sample = now
                self._sample(t, now)
            if t.status == "PENDING" and now >= self._deadline(t):
                self._fill_window_over(t, now)
            if now.time() >= p["unresolved_after"] and t.status in ("PENDING", "OPEN", "EXITED"):
                self._unresolve(t, now)
            self._maybe_finish(t, now)
        if not self.day_card_done and now.time() >= p["day_card_at"]:
            self._day_card(now)
        self._save()

    def snapshot(self) -> dict[str, Any]:
        t = self.traded_open()
        pos = None
        if t is not None:
            q = self.quotes(t.strike, t.side)
            pp = t.pos
            pos = {"trade_id": t.row["trade_id"], "side": t.side, "strike": t.strike, "status": t.status,
                   "entry": None if pp is None else pp.entry, "target": None if pp is None else pp.target,
                   "stop": None if pp is None else pp.stop,
                   "bid": None if q is None else q.bid, "ask": None if q is None else q.ask,
                   "to_target": None if (q is None or pp is None or q.bid is None or pp.target is None)
                   else round(pp.target - q.bid, 2),
                   "to_stop": None if (q is None or pp is None or q.bid is None or pp.stop is None)
                   else round(q.bid - pp.stop, 2)}
        return {"stamp": self.stamp, "dry_run": self.p["dry_run"], "halted": self.halted,
                "seq_score": round(self.seq_score, 3), "feed_codes": list(self.last_codes),
                "trades_today": self.trades_today, "stopped_out_today": self.stopped_out_today,
                "position": pos, "cards": list(self.cards),
                "stats": obd_stats.stats_block(self.closed_traded, self.p, self.lot_size, self.seq_score)}

    def close(self) -> None:
        self._save()
        for f in (self.f_signals, self.f_trades, self.f_events, self.f_ticks):
            f.close()

    # -- signals ---------------------------------------------------------

    def _feed_codes(self, card: Mapping[str, Any], ce: Any, pe: Any, view: Any) -> list[str]:
        codes: list[str] = []
        spot = card.get("spot")
        if spot is not None and self.prev_spot is not None and spot == self.prev_spot:
            codes.append("FEED_STALE")
        self.prev_spot = spot
        vchg = card.get("vix_chg")
        if vchg is not None and vchg <= -99:
            codes.append("VIX_FEED_DEAD")
        if ce is None or pe is None or spot is None or view.atm is None:
            codes.append("MISSING_REQUIRED_DATA")
        else:
            for s in (ce, pe):
                for k in ("d9", "d11"):
                    if not isinstance(s.scores.get(k), int | float):
                        codes.append("MISSING_REQUIRED_DATA")
        return list(dict.fromkeys(codes))

    def _eligible(self, now: datetime, is_exp: bool) -> bool:
        if is_exp and self.p["skip_expiry_day"]:
            return False
        return self.p["entry_from"] <= now.time() < self.p["no_entry_after"]

    def _signal(self, row: dict[str, Any], reason: str, card_text: str) -> dict[str, Any]:
        row["reason"], row["card"] = reason, card_text
        self.f_signals.write(row)
        if row["verdict"] != "NO SIGNAL" or reason in ("HALTED", "DRY_RUN"):
            self.cards.append({"ts": row["ts_ist"], "kind": row["verdict"], "text": card_text})
        self._save()
        return row

    def _no_line(self, now: datetime, reason: str, row: Mapping[str, Any]) -> str:
        if row.get("score_ce") is None:
            return f"OBD {now:%H:%M}  {self.index}  no signal · {reason} · COULD NOT READ scores"
        return (f"OBD {now:%H:%M}  {self.index}  no signal · {reason} · CE {row['score_ce']:g} / PE {row['score_pe']:g}"
                f" · D9 CE {row['d9_ce']} / PE {row['d9_pe']}")

    def _shadow_line(self, now: datetime, trig: Mapping[str, Any], row: Mapping[str, Any], view: Any) -> str:
        why = trig["reason"]
        if why == "SHADOW_TREND":
            why += f" ({trig['bear']} D11 = {trig.get('bear_d11')})"
        return (f"OBD SHADOW {now:%H:%M}  {self.index}  {trig['bear']} flagged · would buy {trig['entry']} "
                f"{view.atm:g}  ·  {why}  ·  tracked hypothetically")

    def _entry_card(self, now: datetime, trig: Mapping[str, Any], row: Mapping[str, Any], view: Any, q: Quote,
                    dry: bool) -> str:
        p, units = self.p, p_units(self.p, self.lot_size)
        bear, ent = trig["bear"], trig["entry"]
        tgt, stp = round(q.ask + p["target_points"], 2), round(q.ask - p["stop_points"], 2)
        bs, es = (row["score_ce"], row["score_pe"]) if bear == "CE" else (row["score_pe"], row["score_ce"])
        stop_cost = p["stop_points"] + p["assumed_stop_slip_pts"] + p["assumed_cost_pts"]
        tstop = (now + timedelta(minutes=p["max_hold_min"])).strftime("%H:%M")
        b = self.book_line()
        lines = [
            f"OBD v{obd.VERSION} · stamp {self.stamp} · PAPER / LOG-ONLY          {now:%d-%b-%Y %H:%M} IST",
            f"VERDICT: PAPER TRADE{' (DRY RUN — no position opened)' if dry else ''} — BUY {self.index} "
            f"{view.atm:g} {ent} (ATM) · {p['lots']} lots ({units} units)",
            "",
            "WHY (all must pass)                              VALUE                         RESULT",
            f"1 Bearish-candle flag on exactly one side        {bear} flagged (D9 -2) · {ent} clear  PASS",
            f"2 Flagged side holds the higher score            {bear} {bs:g} vs {ent} {es:g} · lead {bs - es:+g}  PASS",
            f"3 Trend filter: flagged side D11 <= {p['max_bear_d11']}             {bear} D11 = {trig.get('bear_d11')}   PASS",
            f"4 Not expiry day                                 DTE {view.dte}   PASS",
            f"5 Entry window {p['entry_from']:%H:%M}-{p['no_entry_after']:%H:%M}                      {now:%H:%M}   PASS",
            f"6 Daily limits                                   trades {self.trades_today}/{p['max_trades_per_index_day']} "
            f"· no stop-out today   PASS",
            f"7 Entry premium >= {p['min_entry_premium']:g} · spread <= {p['max_spread']:g}        ask {q.ask:.2f} · "
            f"spread {q.ask - q.bid:.2f}   PASS",
            "",
            f"ORDER (paper)   entry {q.ask:.2f} (ask)   target {tgt:.2f} (+{p['target_points']:.2f})   "
            f"stop {stp:.2f} (-{p['stop_points']:.2f})   time stop {tstop}",
            f"MONEY           target +Rs {p['target_points'] * units:,.0f}     stop -Rs {p['stop_points'] * units:,.0f}"
            f"     one stop = {stop_cost / (p['target_points'] - p['assumed_cost_pts']):.1f} wins",
            "",
            "CONTEXT (logged, not gates)",
            f"spot {row['spot']} · regime {row['regime']} · core verdict {row['core_verdict']}",
            f"CE hard-skips: {row['ce_hard_skips'] or '-'} · PE hard-skips: {row['pe_hard_skips'] or '-'}",
            f"tags: gap8 {'yes' if row.get('gap8') else 'no'} · spread_chg_3 / episode: not defined (F-126)",
            "",
            f"BOOK SO FAR (this stamp)   {b}",
        ]
        return "\n".join(lines)

    def book_line(self) -> str:
        st = obd_stats.stats_block(self.closed_traded, self.p, self.lot_size, self.seq_score)
        if st["n"] == 0:
            return (f"closed n = 0 · sequential score {self.seq_score:+.2f} "
                    f"(halt at {self.halt_at:.2f}, accept at {self.accept_at:+.2f})")
        wins = round(st["win_rate"] * st["n"])
        net = sum(float(r["net_pts"]) for r in self.closed_traded)
        return (f"closed {st['n']} · wins {wins} ({100 * st['win_rate']:.0f}%) · break-even "
                f"{100 * st['breakeven_p']:.1f}% · net {net:+.2f} pts/unit · sequential score {self.seq_score:+.2f} "
                f"(halt at {self.halt_at:.2f}, accept at {self.accept_at:+.2f})")

    # -- positions -------------------------------------------------------

    def _start(self, book: str, now: datetime, view: Any, side: str, q: Quote | None) -> str | None:
        if q is None:
            q = self.quotes(view.atm, side)
            if q is None or not q.ask or not q.bid or q.age_s > self.p["quote_max_age_sec"]:
                return None  # baseline needs a live quote too; nothing invented
        self.counter += 1
        tid = f"{now:%Y%m%d}-{self.index}-{book}-{side}-{self.counter}"
        units = p_units(self.p, self.lot_size)
        row: dict[str, Any] = {c: None for c in trade_cols(self.p)}
        row.update(trade_id=tid, stamp=self.stamp, book=book, side=side, strike=view.atm,
                   expiry="" if view.expiry is None else view.expiry.isoformat(), security_id=q.security_id,
                   lots=self.p["lots"], units=units, sig_ts=_iso(now))
        t = Tracked(book, row, float(q.ask), units, now)
        self.open.append(t)
        if book == TRADED:
            self._event(now, tid, "SIGNAL", q.ask, q, units, "signal snapshot")
        self._try_fill(t, now, q)
        return tid

    def _deadline(self, t: Tracked) -> datetime:
        return t.sig_at + timedelta(minutes=self.p["fill_window_min"])

    def _fresh(self, t: Tracked) -> Quote | None:
        q = self.quotes(t.strike, t.side)
        if q is None or q.bid is None or q.bid <= 0 or q.age_s > self.p["quote_max_age_sec"]:
            return None
        return q

    def _try_fill(self, t: Tracked, now: datetime, q: Quote) -> None:
        if t.status != "PENDING" or now >= self._deadline(t) or q.recv == t.last_recv:
            return
        if q.ask is None or q.bid is None or obd.entry_ok(q.bid, q.ask, t.signal_ask, self.p) is not None:
            return
        if q.ask_qty is None or q.ask_qty <= 0:
            return
        t.last_recv = q.recv
        room = t.target_units - sum(u for _, u in t.slices)
        take = min(room, floor(q.ask_qty * self.p["max_ask_qty_frac"]))
        if take <= 0:
            return
        t.slices.append((q.ask, take))
        if t.book == TRADED:
            self._event(now, t.row["trade_id"], "SLICE", q.ask, q, take, f"{take} of displayed {q.ask_qty:g}")
        if sum(u for _, u in t.slices) >= t.target_units:
            self._open(t, now, q)

    def _open(self, t: Tracked, now: datetime, q: Quote | None) -> None:
        units = sum(u for _, u in t.slices)
        vwap = round(sum(px * u for px, u in t.slices) / units, 2)
        pos = obd.Position(0, self.p, units=units)
        pos.fill_at(now, vwap)
        t.pos, t.status = pos, "OPEN"
        t.variants = {n: obd.Variant(n, s, self.p, units, vwap, now) for n, s in self.p["shadow_exits"].items()}
        t.row.update(units=units, entry_ts=_iso(now), fill_delay_sec=round((now - t.sig_at).total_seconds(), 1),
                     entry_px=vwap, entry_bid=None if q is None else q.bid, entry_ask=None if q is None else q.ask,
                     target_px=pos.target, stop_px=pos.stop, fill_slices=len(t.slices))
        if t.book == TRADED:
            self.trades_today += 1
            self._event(now, t.row["trade_id"], "ENTRY", vwap, q, units,
                        f"{len(t.slices)} slice(s) · {'PARTIAL ' if units < t.target_units else ''}fill")

    def _fill_window_over(self, t: Tracked, now: datetime) -> None:
        if t.slices:
            self._open(t, now, None)  # partial: the position is what actually filled
            return
        t.status, t.exit_at = "DONE", now
        t.row.update(exit_ts=_iso(now), exit_reason="NO_FILL")
        if t.book == TRADED:
            self._event(now, t.row["trade_id"], "NO_FILL", None, None, 0, "no fill inside the window")
        self._write_trade(t)

    def _drive(self, t: Tracked, now: datetime) -> None:
        q = self._fresh(t)
        if q is None:
            return
        if t.status == "PENDING":
            self._try_fill(t, now, q)
            return
        self._mark(t, now, q.bid)  # type: ignore[arg-type]

    def _mark(self, t: Tracked, now: datetime, bid: float) -> None:
        pos = t.pos
        assert pos is not None and pos.opened is not None and pos.entry is not None
        if now <= pos.opened:
            return
        if (now - pos.opened).total_seconds() <= self.p["max_hold_min"] * 60:
            for pt in self.p["reach_points"]:
                col = _reach_col(pt)
                if t.row[col] is None and bid >= pos.entry + pt:
                    t.row[col] = round((now - pos.opened).total_seconds(), 1)
        if t.status == "OPEN":
            if t.recovering:
                t.recovering = False
                why = self._recovered(t, now, bid)
                if why:
                    self._exit(t, now, bid, why, bid)
                    return
            reason = pos.on_quote(now, bid)
            if reason is not None:
                self._exit(t, now, pos.exit, reason, bid)  # type: ignore[arg-type]
        for v in t.variants.values():
            v.on_quote(now, bid)

    def _recovered(self, t: Tracked, now: datetime, bid: float) -> str | None:
        """First quote after a restart: a level crossed while down exits at this bid."""
        pos = t.pos
        assert pos is not None and pos.opened is not None and pos.target is not None and pos.stop is not None
        if bid >= pos.target:
            return "RECOVERED_TARGET"
        if bid <= pos.stop:
            return "RECOVERED_SL"
        if now - pos.opened >= timedelta(minutes=self.p["max_hold_min"]) or now.time() >= self.p["force_exit"]:
            return "RECOVERED_TIME"
        return None

    def _exit(self, t: Tracked, now: datetime, px: float, reason: str, trigger_bid: float) -> None:
        pos = t.pos
        assert pos is not None and pos.entry is not None and pos.opened is not None
        pos.exit, pos.reason = px, reason
        t.status, t.exit_at = "EXITED", now
        costs = self._costs(t, px)
        units = pos.units
        gross = round(px - pos.entry, 2)
        cost_pts = None if costs is None else round(costs / units, 3)
        net = None if cost_pts is None else round(gross - cost_pts, 3)
        t.row.update(exit_ts=_iso(now), exit_px=px, exit_reason=reason, trigger_bid=trigger_bid,
                     stop_slippage_pts=round(pos.stop - px, 2) if reason == "SL" else None,  # type: ignore[operator]
                     held_sec=round((now - pos.opened).total_seconds(), 1), gross_pts=gross, cost_pts=cost_pts,
                     net_pts=net, net_rupees=None if net is None else round(net * units, 2),
                     mfe_pts=round(pos.mfe / units, 2), mae_pts=round(pos.mae / units, 2))
        if t.book != TRADED:
            return
        self._event(now, t.row["trade_id"], reason, px, None, units, f"trigger bid {trigger_bid}")
        if reason in ("SL", "RECOVERED_SL"):
            self.stopped_out_today = True
            if self.p["stop_after_daily_stopout"]:
                self._event(now, t.row["trade_id"], "DAILY_STOP", None, None, 0, "no more entries today")
        if not reason.startswith("RECOVERED_") and net is not None:
            self.seq_score += self.w if net > 0 else -self.l
            self.closed_traded.append(dict(t.row))
            if self.seq_score <= self.halt_at and not self.halted:
                self.halted = True
                self._event(now, t.row["trade_id"], "HALT", None, None, 0,
                            f"sequential score {self.seq_score:+.2f} <= {self.halt_at:.2f}: review required")
        self.cards.append({"ts": _iso(now), "kind": "EXIT", "text": self._exit_card(t, now)})

    def _costs(self, t: Tracked, exit_px: float) -> float | None:
        cfg = PaperConfig(lots=1, lot_size=1, charges=self.p["charges"])
        res = net_pnl(cfg, [(px, u) for px, u in t.slices] or [(t.pos.entry, t.pos.units)],  # type: ignore[union-attr]
                      exit_px, t.pos.units)  # type: ignore[union-attr]
        return None if res is None else res[0]

    def _exit_card(self, t: Tracked, now: datetime) -> str:
        r, pos = t.row, t.pos
        assert pos is not None
        held = int(r["held_sec"] // 60)  # always set by _exit before the card is drawn
        slip = "n/a" if r["stop_slippage_pts"] is None else f"{r['stop_slippage_pts']:.2f} pts"
        shadow = " | ".join(f"{n}: {v.reason or 'open'}{'' if v.gross_pts is None else f' {v.gross_pts:+.2f}'}"
                            for n, v in t.variants.items())
        lines = [
            f"OBD EXIT {now:%H:%M}  {self.index} {t.strike:g} {t.side} · {r['lots']} lots · PAPER",
            f"RESULT: {r['exit_reason']}   entry {r['entry_px']:.2f} -> exit {r['exit_px']:.2f}   {r['gross_pts']:+.2f} pts "
            f"gross · costs {r['cost_pts']} · {r['net_pts']} net/unit · Rs {r['net_rupees']} net",
            f"held {held} min · best {r['mfe_pts']:+.2f} · worst {r['mae_pts']:+.2f} (pts/unit) · stop slippage {slip}",
            f"SHADOW EXITS  {shadow}",
            f"BOOK NOW      {self.book_line()}",
        ]
        if r["exit_reason"] == "SL" and self.p["stop_after_daily_stopout"]:
            lines.append("DAILY_STOP armed — no more entries today")
        return "\n".join(lines)

    def _sample(self, t: Tracked, now: datetime) -> None:
        """The 10-second path: written for TRADED (in trade, then 15 min after
        exit) and SHADOW positions; shadows and BASELINE are also evaluated on it."""
        q = self._fresh(t)
        if q is None:
            return
        if t.status == "PENDING":
            self._try_fill(t, now, q)
            return
        pos = t.pos
        assert pos is not None and pos.opened is not None
        if t.book == TRADED:  # evaluated on every tick / poll by _drive; here only recorded
            phase = "IN_TRADE" if t.status == "OPEN" else "POST_EXIT"
            if phase == "IN_TRADE" or (t.exit_at is not None and
                                       now - t.exit_at <= timedelta(minutes=self.p["post_exit_record_min"])):
                self._tick(t, now, q, phase)
            return
        within = now - pos.opened <= timedelta(minutes=self.p["shadow_track_min"])
        if within and t.book != BASELINE:
            self._tick(t, now, q, "SHADOW")
        if within or t.status == "OPEN":  # the main position always runs to its own exit
            self._mark(t, now, q.bid)  # type: ignore[arg-type]

    def _tick(self, t: Tracked, now: datetime, q: Quote, phase: str) -> None:
        self.f_ticks.write({"ts_ist": _iso(now), "trade_id": t.row["trade_id"], "side": t.side, "strike": t.strike,
                            "bid": q.bid, "ask": q.ask, "ltp": q.ltp, "spot": self.spot(), "phase": phase})

    def _unresolve(self, t: Tracked, now: datetime) -> None:
        if t.status == "PENDING":
            self._fill_window_over(t, now)
            return
        if t.status == "OPEN":
            t.status, t.exit_at = "EXITED", now
            t.row.update(exit_ts=_iso(now), exit_reason="UNRESOLVED")
            if t.book == TRADED:
                self._event(now, t.row["trade_id"], "UNRESOLVED", None, None, 0, "no readable quote to exit on")
        for v in t.variants.values():
            if not v.closed:
                v.reason = "UNRESOLVED"
        self._write_trade(t)

    def _maybe_finish(self, t: Tracked, now: datetime) -> None:
        if t.status == "DONE":
            if t in self.open:
                self.open.remove(t)
            return
        if t.status not in ("EXITED", "OPEN") or t.pos is None or t.pos.opened is None:
            return
        if t.book == TRADED:
            if t.status != "EXITED" or t.exit_at is None:
                return
            recording = now - t.exit_at <= timedelta(minutes=self.p["post_exit_record_min"])
            if recording or any(not v.closed for v in t.variants.values()):
                return
        else:
            if t.status == "OPEN":
                return  # the main position runs to its own exit (TIME at max_hold_min at the latest)
            tracking = now - t.pos.opened < timedelta(minutes=self.p["shadow_track_min"])
            if tracking and any(not v.closed for v in t.variants.values()):
                return
            for v in t.variants.values():
                if not v.closed:
                    v.reason = "TRACK_END"  # e.g. the trail variant, which has no time stop
        self._write_trade(t)

    def _write_trade(self, t: Tracked) -> None:
        for n, v in t.variants.items():
            t.row[f"{n}_reason"] = v.reason
            if v.gross_pts is not None and t.row.get("cost_pts") is not None:
                t.row[f"{n}_net_pts"] = round(v.gross_pts - float(t.row["cost_pts"]), 3)
            elif v.gross_pts is not None and t.pos is not None:
                c = self._costs(t, v.exit)  # type: ignore[arg-type]
                t.row[f"{n}_net_pts"] = None if c is None else round(v.gross_pts - c / t.pos.units, 3)
        t.status = "DONE"
        self.f_trades.write(t.row)
        if t in self.open:
            self.open.remove(t)

    def _event(self, now: datetime, tid: str, event: str, price: float | None, q: Quote | None, units: int,
               note: str) -> None:
        self.f_events.write({"ts_ist": _iso(now), "trade_id": tid, "event": event, "price": price,
                             "bid": None if q is None else q.bid, "ask": None if q is None else q.ask,
                             "units": units, "note": note})

    def _day_card(self, now: datetime) -> None:
        self.day_card_done = True
        sig = _read(self.paths["signals"])
        trades = _read(self.paths["trades"])
        flagged = sum(1 for r in sig if r["bear_side"] or r["reason"] == "BOTH_BEARISH")
        shadows = [r for r in sig if r["verdict"] == "SHADOW"]
        traded = [r for r in trades if r["book"] == TRADED and r["exit_reason"] not in ("NO_FILL", "")]
        base = [float(r["net_pts"]) for r in trades if r["book"] == BASELINE and r["net_pts"]]
        by = {k: sum(1 for r in traded if r["exit_reason"] == k) for k in ("TARGET", "SL", "TIME")}
        net = sum(float(r["net_pts"]) for r in traded if r["net_pts"])
        st = obd_stats.stats_block(self.closed_traded, self.p, self.lot_size, self.seq_score)
        days = len({str(r["trade_id"])[:8] for r in self.closed_traded})
        if st["n"] == 0:
            todate = "stamp to date: n = 0 closed"
            status = "status: UNPROVEN — n = 0 · size stays at configured lots"
        else:
            lo, hi = st["wilson90"]
            todate = (f"stamp to date: {st['n']} closed on {days} days · win {100 * st['win_rate']:.0f}% "
                      f"(90% range {100 * lo:.0f}-{100 * hi:.0f}%) · break-even {100 * st['breakeven_p']:.1f}% · "
                      f"E {st['expectancy_pts']:+.2f} pts/unit · score {self.seq_score:+.2f}")
            need = st["trades_still_needed"]
            status = (f"status: {'EDGE NOT YET SHOWN' if not st['size_may_rise'] else 'LOWER BOUND ABOVE BREAK-EVEN'}"
                      f" — {'n/a' if need is None else need} more closed trades needed · size stays {self.p['lots']} lots")
        shadow_kinds = {k: sum(1 for r in shadows if r["reason"] == k) for k in SHADOW_BOOKS}
        lines = [
            f"OBD DAY {now:%d-%b-%Y} · stamp {self.stamp} · PAPER",
            f"scans {len(sig)} · bearish-flag scans {flagged} · signals {len(traded) + len(shadows)} "
            f"(traded {len(traded)}, shadow {len(shadows)}: "
            + ", ".join(f"{k.removeprefix('SHADOW_')} {v}" for k, v in shadow_kinds.items() if v) + ")",
            f"traded: {len(traded)} closed · TARGET {by['TARGET']} / SL {by['SL']} / TIME {by['TIME']} · "
            f"net {net:+.2f} pts/unit (+Rs {net * p_units(self.p, self.lot_size):,.0f})",
            "no-signal baseline today (same exit, every eligible scan, both sides): "
            + (f"{sum(base) / len(base):+.2f} pts/unit (n = {len(base)})" if base else "n = 0"),
            todate, status,
        ]
        text = "\n".join(lines)
        self.cards.append({"ts": _iso(now), "kind": "DAY", "text": text})
        self._event(now, "", "DAY_CARD", None, None, 0, text)

    # -- state -------------------------------------------------------------

    def _save(self) -> None:
        body = {"stamp": self.stamp, "day": self.day.isoformat(), "params": obd.params_to_raw(self.p),
                "lot_size": self.lot_size, "trades_today": self.trades_today,
                "stopped_out_today": self.stopped_out_today, "counter": self.counter,
                "seq_scores": {**self._other_scores, self.stamp: self.seq_score},
                "halted": {**self._other_halts, self.stamp: self.halted},
                "day_card_done": self.day_card_done, "prev_spot": self.prev_spot,
                "open": [t.to_state() for t in self.open]}
        tmp = self.state_path.with_suffix(".tmp")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(body, default=str), encoding="utf-8")
        os.replace(tmp, self.state_path)

    _other_scores: dict[str, float] = {}
    _other_halts: dict[str, bool] = {}

    def _restore(self) -> None:
        self._other_scores, self._other_halts = {}, {}
        if not self.state_path.exists():
            return
        body = json.loads(self.state_path.read_text(encoding="utf-8"))
        scores, halts = dict(body.get("seq_scores") or {}), dict(body.get("halted") or {})
        self.seq_score = float(scores.pop(self.stamp, 0.0))
        self.halted = bool(halts.pop(self.stamp, False))  # set false here by hand after KD's review
        self._other_scores, self._other_halts = scores, halts
        params = obd.parse_params(body["params"])  # positions keep the params they were opened under
        restored = [Tracked.from_state(st, params) for st in body.get("open") or []]
        if body.get("day") == self.day.isoformat():
            self.trades_today = int(body["trades_today"])
            self.stopped_out_today = bool(body["stopped_out_today"])
            self.counter = int(body["counter"])
            self.day_card_done = bool(body["day_card_done"])
            self.prev_spot = body.get("prev_spot")
            for t in restored:
                t.recovering = t.book == TRADED and t.status == "OPEN"
                self.open.append(t)
            return
        # a previous session's positions: closed, never priced, into THAT day's file
        old = body.get("day")
        for t in restored:
            if t.status == "DONE":
                continue
            reason = "NO_FILL" if t.status == "PENDING" else "UNRESOLVED"
            if t.status != "EXITED":
                t.row.update(exit_reason=reason)
            for v in t.variants.values():
                if not v.closed:
                    v.reason = "UNRESOLVED"
            for n, v in t.variants.items():
                t.row[f"{n}_reason"] = v.reason
            if old:
                d = old.replace("-", "")
                f = CsvAppend(self.log_dir / d / f"iof_obd_trades_{d}.csv", trade_cols(params))
                f.write(t.row)
                f.close()

    def _load_closed_traded(self) -> list[dict[str, Any]]:
        rows = []
        for f in sorted(self.log_dir.glob("*/iof_obd_trades_*.csv")):
            for r in _read(f):
                if (r["stamp"] == self.stamp and r["book"] == TRADED and r["net_pts"]
                        and r["exit_reason"] in ("TARGET", "SL", "TIME", "EOD")):
                    rows.append(r)
        return rows


def p_units(p: Mapping[str, Any], lot_size: int) -> int:
    return int(p["lots"]) * int(lot_size)


def _read(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


# ---------------------------------------------------------------------------
# Report -- per stamp, per book, never pooled (task spec s.7)
# ---------------------------------------------------------------------------

BREAK_EVEN_NOTE = ("Break-even (s.7): with +6 / -20 points, 0.75 points stop slippage and 0.92 points cost, the "
                   "win rate must exceed 81.0%. Backtest proxy: 90%. One stop = 21.67 points (Rs 1,409 per lot) "
                   "= 4.3 winning trades.")
CLOSED = ("TARGET", "SL", "TIME", "EOD")


def report(log_dir: Path, p: Mapping[str, Any], lot_size: int, seq_scores: Mapping[str, float] | None = None
           ) -> dict[str, Any]:
    sig = [r for f in sorted(log_dir.glob("*/iof_obd_signals_*.csv")) for r in _read(f)]
    trades = [r for f in sorted(log_dir.glob("*/iof_obd_trades_*.csv")) for r in _read(f)]
    out: dict[str, Any] = {"note": BREAK_EVEN_NOTE, "stamps": []}
    for st in sorted({r["stamp"] for r in sig} | {r["stamp"] for r in trades}):
        s_rows = [r for r in sig if r["stamp"] == st]
        t_rows = [r for r in trades if r["stamp"] == st]
        traded_sig = [r for r in s_rows if r["verdict"] == "PAPER TRADE"]
        books = [_book(t_rows, b, p) for b in (TRADED, *SHADOW_BOOKS, BASELINE)]
        closed = [r for r in t_rows if r["book"] == TRADED and r["exit_reason"] in CLOSED and r["net_pts"]]
        out["stamps"].append({
            "stamp": st, "evaluations": len(s_rows),
            "days": len({r["ts_ist"][:10] for r in s_rows}),
            "flagged_scans": sum(1 for r in s_rows if r["bear_side"] or r["reason"] == "BOTH_BEARISH"),
            "signals_traded": len(traded_sig), "signals_shadow": sum(1 for r in s_rows if r["verdict"] == "SHADOW"),
            "signal_days": len({r["ts_ist"][:10] for r in traded_sig}),
            "episodes": None,  # episode_id is undefined (F-126)
            "reasons": _count(s_rows, "reason"), "books": books,
            "splits": "spread_chg_3 / episode_scan_no splits unavailable: tags undefined (F-126)",
            "stats": obd_stats.stats_block(closed, p, lot_size, _score_of(seq_scores, st)),
        })
    return out


def _score_of(scores: Mapping[str, float] | None, st: str) -> float:
    """The stamp's sequential score; a stamp with no closed trade is at its defined start, 0 (s.7a)."""
    if scores and st in scores:
        return float(scores[st])
    return 0.0


def _count(rows: list[dict[str, str]], key: str) -> list[dict[str, Any]]:
    c = Counter(r[key] for r in rows)
    return [{key: k, "n": v} for k, v in c.most_common()]


def _f(v: str) -> float | None:
    return None if v in ("", None) else float(v)


def _book(rows: list[dict[str, str]], book: str, p: Mapping[str, Any]) -> dict[str, Any]:
    mine = [r for r in rows if r["book"] == book]
    closed = [r for r in mine if r["exit_reason"] in CLOSED and r["net_pts"]]
    filled = [r for r in mine if r["entry_px"]]
    n = len(closed)
    nets = [float(r["net_pts"]) for r in closed]

    def share(k: str) -> float | None:
        return None if n == 0 else round(sum(1 for r in closed if r["exit_reason"] == k) / n, 3)

    out: dict[str, Any] = {
        "book": book, "positions": len(mine), "filled": len(filled), "closed": n,
        "days": len({r["trade_id"][:8] for r in closed}),
        "target_share": share("TARGET"), "sl_share": share("SL"), "time_share": share("TIME"),
        "eod_share": share("EOD"),
        "expectancy_pts": None if not nets else round(sum(nets) / n, 3),
        "expectancy_rupees": None if not closed else round(sum(float(r["net_rupees"]) for r in closed) / n, 2),
        "total_net_rupees": None if not closed else round(sum(float(r["net_rupees"]) for r in closed), 2),
        "avg_mfe_pts": None if n == 0 else round(sum(float(r["mfe_pts"]) for r in closed) / n, 3),
        "avg_mae_pts": None if n == 0 else round(sum(float(r["mae_pts"]) for r in closed) / n, 3),
        "no_fill": sum(1 for r in mine if r["exit_reason"] == "NO_FILL"),
        "unresolved": sum(1 for r in mine if r["exit_reason"] == "UNRESOLVED"),
        "recovered": sum(1 for r in mine if (r["exit_reason"] or "").startswith("RECOVERED_")),
    }
    for pt in p["reach_points"]:
        col = _reach_col(pt)
        for mins in (15, 30, 60):
            hit = sum(1 for r in filled if _f(r.get(col, "")) is not None and float(r[col]) <= mins * 60)
            out[f"{col.removeprefix('sec_to_')}_within_{mins}m"] = None if not filled else round(hit / len(filled), 3)
    for name in p["shadow_exits"]:
        vals = [float(r[f"{name}_net_pts"]) for r in filled if r.get(f"{name}_net_pts")]
        out[f"exit_{name}_expectancy_pts"] = None if not vals else round(sum(vals) / len(vals), 3)
    return out
