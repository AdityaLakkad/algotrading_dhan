"""Historical analysis of the paper logs -- pure, no Streamlit, no clock.

Reads what `paper.py` (monitor) or `run_paper` (framework) wrote and answers
three questions: what did the signals say, what did the paper book make, and do
the logs agree with each other and with the ladder rule (`verify_day`).

A number that is not in the files is `None`, never 0: days logged before the
per-trade file existed have P&L but no max upside / drawdown, and say so.

Layout it understands: `<base>/<YYYYMMDD>/<strategy>_<kind>_<YYYYMMDD>.<ext>`,
and the older flat `<base>/<strategy>_<kind>_<YYYYMMDD>.<ext>`.
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from datetime import datetime
from datetime import time as dtime
from pathlib import Path
from typing import Any

from .paper import TRADE_COLUMNS, Trade, trades_from_events

_DAY = re.compile(r"^\d{8}$")
_FLAT = re.compile(r"_(?:ladder|signals|both_sides|trades|run)_(\d{8})\.(?:csv|log)$")
KINDS = {"signals": "csv", "both_sides": "csv", "ladder": "csv", "trades": "csv", "run": "log"}


def list_days(base: Path, strategy: str = "iof") -> list[str]:
    """Days with at least one log, newest first (dated folders and legacy flat files)."""
    days: set[str] = set()
    if base.is_dir():
        for p in base.iterdir():
            if p.is_dir() and _DAY.match(p.name) and any(p.glob(f"{strategy}_*")):
                days.add(p.name)
            elif p.is_file() and p.name.startswith(f"{strategy}_") and (m := _FLAT.search(p.name)):
                days.add(m.group(1))
    return sorted(days, reverse=True)


def day_paths(base: Path, day: str, strategy: str = "iof") -> dict[str, Path]:
    """Existing files for a day; the dated folder wins over a legacy flat file."""
    out: dict[str, Path] = {}
    for kind, ext in KINDS.items():
        name = f"{strategy}_{kind}_{day}.{ext}"
        for cand in (base / day / name, base / name):
            if cand.is_file():
                out[kind] = cand
                break
    return out


def read_csv(path: Path | None) -> list[dict[str, str]]:
    if path is None or not path.is_file():
        return []
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def f(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _clean(rows: list[dict[str, str]], key: str) -> tuple[list[dict[str, str]], int]:
    """Keep rows whose timestamp parses; a log with stray lines must not take the page down.
    The dropped count is reported, never hidden."""
    good = []
    for r in rows:
        try:
            datetime.fromisoformat(r[key])
        except (KeyError, TypeError, ValueError):
            continue
        good.append(r)
    return good, len(rows) - len(good)


@dataclass
class DayData:
    day: str
    paths: dict[str, Path]
    signals: list[dict[str, str]]
    both_sides: list[dict[str, str]]
    events: list[dict[str, str]]
    trades: list[Trade]
    stats: dict[int, dict[str, str]]  # trade_no -> row of the per-trade file
    trade_rows: list[dict[str, Any]] = field(default_factory=list)
    unreadable_rows: int = 0


def load_day(base: Path, day: str, strategy: str = "iof") -> DayData:
    paths = day_paths(base, day, strategy)
    bad = 0
    parts = []
    for kind, key in (("signals", "ts_ist"), ("both_sides", "ts_ist"), ("ladder", "ts_ist"), ("trades", "entry_ts")):
        rows, n = _clean(read_csv(paths.get(kind)), key)
        parts.append(rows)
        bad += n
    signals, both, events, trade_rows = parts
    trades = trades_from_events(events)  # type: ignore[arg-type]
    stats = {int(n): r for r in trade_rows if (n := f(r.get("trade_no"))) is not None}
    d = DayData(day, paths, signals, both, events, trades, stats, unreadable_rows=bad)  # type: ignore[arg-type]
    d.trade_rows = trade_table(d)
    return d


def trade_table(d: DayData) -> list[dict[str, Any]]:
    rows = []
    for t in d.trades:
        st = d.stats.get(t.no)
        complete = None if st is None else (f(st.get("excursion_complete")) == 1)
        rows.append({
            "day": d.day, "no": t.no, "side": t.side, "strike": t.strike, "entry_ts": t.entry_ts,
            "exit_ts": t.exit_ts, "adds": t.adds, "lots": t.total_lots, "avg_entry": t.avg_entry,
            "exit_event": t.exit_event, "exit_price": t.exit_price, "pnl": t.pnl_rupees, "status": t.status,
            "max_upside": None if st is None else f(st.get("max_upside_rupees")),
            "max_drawdown": None if st is None else f(st.get("max_drawdown_rupees")),
            "excursion_complete": complete,
        })
    return rows


def summarize(d: DayData) -> dict[str, Any]:
    closed = [r for r in d.trade_rows if r["pnl"] is not None]
    pnl = [r["pnl"] for r in closed]
    ups = [r["max_upside"] for r in closed if r["max_upside"] is not None]
    dds = [r["max_drawdown"] for r in closed if r["max_drawdown"] is not None]
    verdicts: dict[str, int] = {}
    for s in d.signals:
        verdicts[s.get("verdict", "")] = verdicts.get(s.get("verdict", ""), 0) + 1
    return {
        "day": d.day, "scans": len(d.signals), "enter_scans": verdicts.get("ENTER", 0),
        "trades": len(d.trades), "closed": len(closed), "wins": sum(p > 0 for p in pnl),
        "losses": sum(p < 0 for p in pnl), "pnl": round(sum(pnl), 2) if pnl else None,
        "best": max(pnl) if pnl else None, "worst": min(pnl) if pnl else None,
        "avg_max_upside": round(sum(ups) / len(ups), 2) if ups else None,
        "avg_max_drawdown": round(sum(dds) / len(dds), 2) if dds else None,
        "worst_drawdown": min(dds) if dds else None,
        "refused": sum(e.get("event") == "REFUSED" for e in d.events), "verdicts": verdicts,
    }


def cumulative(days: list[DayData]) -> dict[str, Any]:
    """Aggregate closed trades across days (oldest first). Unknown stays None, never 0:
    upside / drawdown averages use only trades that recorded them."""
    days = sorted(days, key=lambda d: d.day)
    trades = [r for d in days for r in d.trade_rows if r["pnl"] is not None]
    pnl = [r["pnl"] for r in trades]
    wins, losses = [p for p in pnl if p > 0], [p for p in pnl if p < 0]
    day_pnl = {d.day: round(sum(r["pnl"] for r in d.trade_rows if r["pnl"] is not None), 2)
               for d in days if any(r["pnl"] is not None for r in d.trade_rows)}
    peak = run = worst_dd = 0.0
    for p in pnl:  # peak-to-trough of the trade-by-trade equity curve
        run += p
        peak = max(peak, run)
        worst_dd = min(worst_dd, run - peak)
    ups = [r["max_upside"] for r in trades if r["max_upside"] is not None]
    dds = [r["max_drawdown"] for r in trades if r["max_drawdown"] is not None]
    mean = (lambda xs: round(sum(xs) / len(xs), 2) if xs else None)  # noqa: E731
    by_exit: dict[str, int] = {}
    for r in trades:
        by_exit[r["exit_event"]] = by_exit.get(r["exit_event"], 0) + 1
    return {
        "days": len(days), "trading_days": len(day_pnl), "trades": len(trades), "wins": len(wins),
        "losses": len(losses), "flat": len(pnl) - len(wins) - len(losses),
        "win_rate": round(100 * len(wins) / len(pnl), 1) if pnl else None,
        "pnl": round(sum(pnl), 2) if pnl else None, "avg_pnl": mean(pnl), "avg_win": mean(wins),
        "avg_loss": mean(losses),
        "profit_factor": round(sum(wins) / -sum(losses), 2) if losses else None,
        "best_trade": max(pnl) if pnl else None, "worst_trade": min(pnl) if pnl else None,
        "winning_days": sum(v > 0 for v in day_pnl.values()), "losing_days": sum(v < 0 for v in day_pnl.values()),
        "best_day": max(day_pnl.values()) if day_pnl else None,
        "worst_day": min(day_pnl.values()) if day_pnl else None,
        "max_equity_drawdown": round(worst_dd, 2) if pnl else None,
        "avg_max_upside": mean(ups), "avg_max_drawdown": mean(dds), "worst_trade_drawdown": min(dds) if dds else None,
        "with_excursions": len(ups), "by_exit": by_exit, "day_pnl": day_pnl,
    }


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    status: str  # PASS | FAIL | WARN | SKIP
    detail: str


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s)


def _slot(s: str) -> str:
    t = _ts(s)
    return f"{t:%Y-%m-%d} {t.hour:02d}:{t.minute - t.minute % 5:02d}"


def verify_day(d: DayData, *, target_pts: float, stop_pts: float, max_adds: int,
               last_entry: dtime = dtime(15, 15), tol: float = 0.011,
               entry_gate: str = "enter") -> list[Check]:
    """Cross-check the logs against each other and against the ladder rule.
    The rule's parameters come from the caller (the monitor's settings)."""
    out: list[Check] = []

    def add(name: str, bad: list[str], ok: str, level: str = "FAIL") -> None:
        out.append(Check(name, level if bad else "PASS", "; ".join(bad[:6]) + (f" (+{len(bad) - 6} more)" if len(bad) > 6 else "") if bad else ok))

    if not d.signals:
        return [Check("signals present", "FAIL", "no signals file for this day")]

    # 1. signals vs both_sides: same scans, same verdicts
    if d.both_sides:
        a = {r["ts_ist"]: r for r in d.signals}
        b = {r["ts_ist"]: r for r in d.both_sides}
        bad = [f"{k[11:16]} only in {'signals' if k in a else 'both_sides'}" for k in a.keys() ^ b.keys()]
        bad += [f"{k[11:16]} verdict {a[k]['verdict']} vs {b[k]['verdict']}" for k in a.keys() & b.keys()
                if a[k]["verdict"] != b[k]["verdict"] or a[k]["chosen_side"] != b[k]["chosen_side"]]
        add("signals and both-sides logs agree", sorted(bad), f"{len(a)} scans match")
    else:
        out.append(Check("signals and both-sides logs agree", "SKIP", "no both-sides file"))

    sig_by_slot = {_slot(r["ts_ist"]): r for r in d.signals}
    both_by_slot = {_slot(r["ts_ist"]): r for r in d.both_sides}
    entries = [e for e in d.events if e.get("event") == "ENTRY"]

    # 2. every ENTRY sits on an ENTER scan of the same side, strike and price
    bad = []
    for e in entries:
        sg = sig_by_slot.get(_slot(e["ts_ist"]))
        if sg is None or sg.get("verdict") != "ENTER":
            bad.append(f"{e['ts_ist'][11:19]} entry without an ENTER scan")
            continue
        if sg.get("chosen_side") != e.get("side"):
            bad.append(f"{e['ts_ist'][11:19]} side {e.get('side')} vs signal {sg.get('chosen_side')}")
        bs = both_by_slot.get(_slot(e["ts_ist"]))
        if bs is not None:
            if f(bs.get("trade_strike")) != f(e.get("strike")):
                bad.append(f"{e['ts_ist'][11:19]} strike {e.get('strike')} vs scan {bs.get('trade_strike')}")
            px, ref = f(e.get("price")), f(bs.get("trade_entry"))
            if px is None or ref is None or abs(px - ref) > tol:
                bad.append(f"{e['ts_ist'][11:19]} entry {px} vs scan LTP {ref}")
    add("every entry matches its ENTER scan (side, strike, price)", bad, f"{len(entries)} entries checked")

    # 3. no ENTER silently dropped: it opened, was refused, or a position was open
    spans = [(_ts(t.entry_ts), _ts(t.exit_ts) if t.exit_ts else datetime.max) for t in d.trades]
    handled = {_slot(e["ts_ist"]) for e in d.events if e.get("event") in ("ENTRY", "REFUSED")}
    bad = []
    for r in d.signals:
        if r.get("verdict") != "ENTER":
            continue
        if entry_gate == "live" and r.get("decision") != "TAKE":
            continue  # F-123: the live-only gate does not open LOG-ONLY cards by design
        t = _ts(r["ts_ist"])
        if t.time() > last_entry or _slot(r["ts_ist"]) in handled or any(s < t <= e for s, e in spans):
            continue
        bad.append(f"{r['ts_ist'][11:16]} ENTER with nothing logged")
    add("every ENTER scan opened, was refused, or met an open position", bad, "none dropped", "WARN")

    # 4. entries respect the last-entry time
    bad = [e["ts_ist"][11:19] for e in entries if _ts(e["ts_ist"]).time() > last_entry]
    add(f"no entry after {last_entry:%H:%M}", [f"entry at {x}" for x in bad], "ok")

    # 5. levels re-struck off the average after every fill
    bad = []
    for e in d.events:
        if e.get("event") in ("ENTRY", "ADD"):
            avg, tgt, stp = f(e.get("avg_entry")), f(e.get("target")), f(e.get("stop"))
            if None in (avg, tgt, stp) or abs(tgt - avg - target_pts) > tol or abs(avg - stp - stop_pts) > tol:  # type: ignore[operator]
                bad.append(f"{e['ts_ist'][11:19]} {e['event']} avg {avg} target {tgt} stop {stp}")
    add(f"target = avg+{target_pts:g}, stop = avg-{stop_pts:g} on every fill", bad, "levels consistent")

    # 6. adds: bounded, filled at the prior stop, average recomputed from fills
    bad = []
    cur: list[tuple[float, int]] = []
    last_stop: float | None = None
    for e in d.events:
        k = e.get("event")
        if k == "ENTRY":
            cur, last_stop = [(f(e["price"]) or 0.0, int(f(e["lots"]) or 0))], f(e.get("stop"))
        elif k == "ADD" and cur:
            px, lots = f(e.get("price")), int(f(e.get("lots")) or 0)
            if px is None or last_stop is None or abs(px - last_stop) > tol:
                bad.append(f"{e['ts_ist'][11:19]} ADD at {px} but stop was {last_stop}")
            cur.append((px or 0.0, lots))
            avg = sum(p * n for p, n in cur) / sum(n for _, n in cur)
            if abs(avg - (f(e.get("avg_entry")) or 0)) > tol:
                bad.append(f"{e['ts_ist'][11:19]} avg {e.get('avg_entry')} vs recomputed {avg:.2f}")
            if int(f(e.get("adds_used")) or 0) > max_adds:
                bad.append(f"{e['ts_ist'][11:19]} {e.get('adds_used')} adds > {max_adds}")
            last_stop = f(e.get("stop"))
    add("averaging fills at the stop, average recomputed, within the cap", bad, "ok")

    # 7. realized P&L recomputes, with one consistent lot size
    bad, sizes = [], set()
    for e in d.events:
        if e.get("event") in ("TARGET", "STOP", "EOD") and f(e.get("pnl_rupees")) is not None:
            px, avg, lots, pnl = f(e["price"]), f(e["avg_entry"]), f(e["lots"]), f(e["pnl_rupees"])
            if None in (px, avg, lots) or px == avg or not lots:
                continue
            size = pnl / ((px - avg) * lots)  # type: ignore[operator]
            sizes.add(round(size, 1))
            if abs(size - round(size)) > 0.02:
                bad.append(f"{e['ts_ist'][11:19]} implied lot size {size:.2f}")
    if len(sizes) > 1:
        bad.append(f"inconsistent implied lot sizes {sorted(sizes)}")
    add("closed P&L = (exit - avg) x lots x lot size", bad,
        f"implied lot size {sorted(sizes)[0]:g}" if sizes else "no closed trade to test")

    # 8. every position closed
    bad = [f"trade {t.no} {t.status}" for t in d.trades if t.exit_event is None or t.status == "UNPRICED"]
    add("every trade closed and priced", bad, f"{len(d.trades)} trades", "WARN")

    # 9. excursions bracket the realized P&L
    if not d.stats:
        out.append(Check("max upside / drawdown recorded", "SKIP", "no per-trade file (day logged before it existed)"))
    else:
        bad = []
        for r in d.trade_rows:
            if r["pnl"] is None:
                continue
            if r["max_upside"] is None or r["max_drawdown"] is None:
                bad.append(f"trade {r['no']} has no excursion row")
            elif r["max_upside"] < max(r["pnl"], 0) - tol or r["max_drawdown"] > min(r["pnl"], 0) + tol:
                bad.append(f"trade {r['no']} P&L {r['pnl']} outside [{r['max_drawdown']}, {r['max_upside']}]")
        add("max drawdown <= P&L <= max upside for every trade", bad, "excursions bracket every P&L")
        partial = [str(r["no"]) for r in d.trade_rows if r["excursion_complete"] is False]
        if partial:
            out.append(Check("excursions complete", "WARN", f"trade(s) {', '.join(partial)} restored after a restart: partial"))
    return out


__all__ = ["TRADE_COLUMNS", "Check", "DayData", "day_paths", "list_days", "load_day", "summarize", "verify_day"]
