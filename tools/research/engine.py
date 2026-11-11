"""Day-by-day backtest of long-option intraday strategies on NIFTY 1m bars.

Conventions (all deliberately conservative):
  * a signal is formed on a CLOSED 1m bar and filled at the NEXT bar's open;
  * exits are levels on the underlying; if a bar touches both stop and target, the stop wins;
    a bar that gaps through a level fills at its open, not at the level;
  * the option bought is the ATM strike (rounded to 50) at entry, nearest weekly expiry;
  * premium at entry/exit comes from options.premium (BS on k*VIX, minute VIX);
  * every trade pays options.costs (brokerage, STT, txn, SEBI, stamp, GST, slippage both sides).
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date

import numpy as np
import pandas as pd

import options
from data import expiry_for

QTY = 65  # research P&L is per 1 lot of the current size
STRIKE_STEPS_ITM = 0  # 0 = ATM; 1 = one 50-pt strike in the money (CE lower, PE higher)


@dataclass
class Signal:
    i: int                      # index of the closed bar that formed the signal (fill at i+1 open)
    call: bool                  # True = buy CE (long view), False = buy PE
    stop: float | None = None   # underlying level
    target: float | None = None
    trail: float | None = None  # underlying points below the best close (long) / above (short)
    exit_by: int | None = None  # last bar index to hold (exit at its close)
    tag: str = ""
    exit_fn: Callable[[int, float], bool] | None = None  # (bar i, close) -> exit now at close


@dataclass
class Trade:
    day: date
    tag: str
    call: bool
    entry_ts: pd.Timestamp
    exit_ts: pd.Timestamp
    s_in: float
    s_out: float
    p_in: float
    p_out: float
    why: str
    gross: float = 0.0
    cost: float = 0.0
    net: float = 0.0
    mfe_pts: float = 0.0  # best underlying excursion in the trade's favour
    extra: dict = field(default_factory=dict)


def simulate(day: date, df: pd.DataFrame, sig: Signal, dte: int, slip: float, qty: int = QTY) -> Trade | None:
    o, h, l, c, v = (df[k].to_numpy() for k in ("o", "h", "l", "c", "vix"))
    n = len(df)
    e = sig.i + 1
    if e >= n:
        return None
    mins = df.index.hour * 60 + df.index.minute
    s_in = o[e]
    strike = round(s_in / 50.0) * 50.0 + (-50.0 if sig.call else 50.0) * STRIKE_STEPS_ITM
    vix_in = v[sig.i]
    if not np.isfinite(vix_in) or vix_in <= 0:
        return None  # no vol, no price: refuse rather than invent (CLAUDE.md rule 2)
    p_in = options.premium(s_in, strike, sig.call, vix_in, dte, int(mins[e]))
    if p_in < 5.0:
        return None
    last = min(sig.exit_by if sig.exit_by is not None else n - 1, n - 1)
    stop, target = sig.stop, sig.target
    best = s_in
    s_out, j, why = c[last], last, "time"
    sign = 1.0 if sig.call else -1.0
    for k in range(e, last + 1):
        # stop / target on the bar's range; gap-through fills at the open
        if stop is not None:
            hit = l[k] <= stop if sig.call else h[k] >= stop
            if hit:
                s_out = min(o[k], stop) if sig.call else max(o[k], stop)
                j, why = k, "stop"
                break
        if target is not None:
            hit = h[k] >= target if sig.call else l[k] <= target
            if hit:
                s_out = max(o[k], target) if sig.call else min(o[k], target)
                j, why = k, "target"
                break
        best = max(best, h[k]) if sig.call else min(best, l[k])
        if sig.exit_fn is not None and k > e and sig.exit_fn(k, c[k]):
            s_out, j, why = c[k], k, "rule"
            break
        if sig.trail is not None:
            ts = (max(c[e:k + 1]) - sig.trail) if sig.call else (min(c[e:k + 1]) + sig.trail)
            stop = ts if stop is None else (max(stop, ts) if sig.call else min(stop, ts))
    vix_out = v[j] if np.isfinite(v[j]) and v[j] > 0 else vix_in
    exit_min = int(mins[j]) + (1 if why == "time" or why == "rule" else 0)
    p_out = options.premium(s_out, strike, sig.call, vix_out, dte, exit_min)
    gross = (p_out - p_in) * qty
    cost = options.costs(p_in, p_out, qty, slip)
    mfe = sign * (best - s_in)
    return Trade(day, sig.tag, sig.call, df.index[e], df.index[j], s_in, s_out, p_in, p_out, why,
                 gross, cost, gross - cost, mfe)


StrategyFn = Callable[[date, pd.DataFrame, dict], Iterable[Signal]]


def run(bars: pd.DataFrame, feats: pd.DataFrame, strat: StrategyFn, slip: float = 0.75,
        start: str | None = None, end: str | None = None, one_at_a_time: bool = True) -> pd.DataFrame:
    days = sorted(bars.day.unique())
    tdays = {pd.Timestamp(d).date() for d in days}
    out: list[Trade] = []
    for d in days:
        dd = pd.Timestamp(d)
        if (start and dd < pd.Timestamp(start)) or (end and dd > pd.Timestamp(end)):
            continue
        if dd not in feats.index:
            continue
        f = feats.loc[dd].to_dict()
        df = bars[bars.day == dd]
        day = dd.date()
        dte = (expiry_for(day, tdays) - day).days
        busy_until = -1
        for sig in strat(day, df, f):
            if one_at_a_time and sig.i < busy_until:
                continue
            t = simulate(day, df, sig, dte, slip)
            if t is None:
                continue
            t.extra = {"dte": dte, **{k: f[k] for k in f}}
            out.append(t)
            busy_until = df.index.get_loc(t.exit_ts)
    if not out:
        return pd.DataFrame()
    rows = []
    for t in out:
        r = {k: getattr(t, k) for k in ("day", "tag", "call", "entry_ts", "exit_ts", "s_in", "s_out", "p_in",
                                         "p_out", "why", "gross", "cost", "net", "mfe_pts")}
        r.update(t.extra)
        rows.append(r)
    return pd.DataFrame(rows)


def stats(t: pd.DataFrame, col: str = "net") -> dict:
    if t.empty:
        return {"n": 0}
    daily = t.groupby("day")[col].sum()
    alld = daily  # per trading day with trades
    eq = daily.cumsum()
    dd = (eq - eq.cummax()).min()
    wins = t[col] > 0
    pf = t.loc[wins, col].sum() / max(-t.loc[~wins, col].sum(), 1e-9)
    years = max((pd.Timestamp(t.day.max()) - pd.Timestamp(t.day.min())).days / 365.25, 1e-9)
    sharpe = (alld.mean() / alld.std() * np.sqrt(250 * len(alld) / (years * 250))) if alld.std() > 0 else np.nan
    return {"n": len(t), "per_yr": round(len(t) / years, 1), "win%": round(100 * wins.mean(), 1),
            "avg": round(t[col].mean(), 0), "total": round(t[col].sum(), 0), "pf": round(pf, 2),
            "maxDD": round(dd, 0), "sharpe": round(sharpe, 2), "avg_win": round(t.loc[wins, col].mean(), 0),
            "avg_loss": round(t.loc[~wins, col].mean(), 0)}
