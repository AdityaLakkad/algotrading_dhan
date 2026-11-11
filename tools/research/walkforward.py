"""Walk-forward regime selection for the noise-momentum strategy (pre-registered 2026-11-11).

Fixed BEFORE running (do not tune after seeing results):
  * base trades: noise momentum, VWAP exit, 1x band, 1x stop (validate.py "vwap"), IS + VAL only
  * menu of filters, each a single economically-motivated condition known at entry time
  * at the start of each quarter Q (2023Q1 .. 2025Q3), using ONLY the 4 quarters before Q:
      pick the filter with the highest trailing NET total among filters with >= 30 trades;
      if that filter's trailing profit factor < 1.0, sit Q out (the strategy itself is
      out of regime -- "strategy momentum")
  * sensitivity, reported alongside, not chosen from: expanding window instead of 4 quarters
"""

from __future__ import annotations

import numpy as np
import pandas as pd

import data

R = data.RAW.parent


def or30_ratio(bars: pd.DataFrame) -> pd.Series:
    """First-30-minute range / mean of the previous 20 days' first-30-minute range (known at 09:45)."""
    first = bars[(bars.index.hour == 9) & (bars.index.minute < 45)]
    g = first.groupby("day")
    rng = (g.h.max() - g.l.min()) / g.o.first()
    return rng / rng.shift(1).rolling(20, min_periods=20).mean()


def trades() -> pd.DataFrame:
    t = pd.concat([pd.read_parquet(R / f"noise_vwap_{p}.parquet") for p in ("IS", "VAL")])
    t["day"] = pd.to_datetime(t.day)
    b = data.bars()
    t["or30"] = t.day.map(or30_ratio(b))
    vix_med = t.groupby("day").vix_open.first().rolling(250, min_periods=60).median().shift(1)
    t["vix_med"] = t.day.map(vix_med)
    gap_med = t.groupby("day").gap.first().abs().rolling(250, min_periods=60).median().shift(1)
    t["gap_med"] = t.day.map(gap_med)
    t["q"] = t.day.dt.to_period("Q")
    return t


MENU = {
    "F0 all": lambda t: np.ones(len(t), bool),
    "F1 no expiry": lambda t: t.dte != 0,
    "F2 F1 + vol high": lambda t: (t.dte != 0) & (t.vix_open >= t.vix_med),
    "F3 F1 + vol low": lambda t: (t.dte != 0) & (t.vix_open < t.vix_med),
    "F4 F1 + active open": lambda t: (t.dte != 0) & (t.or30 >= 1.0),
    "F5 F1 + with trend": lambda t: (t.dte != 0) & np.where(t.call, t.trend20 > 0, t.trend20 < 0),
    "F6 F1 + big gap": lambda t: (t.dte != 0) & (t.gap.abs() >= t.gap_med),
}


def pf(s: pd.Series) -> float:
    return float(s[s > 0].sum() / max(-s[s <= 0].sum(), 1.0))


def walk(t: pd.DataFrame, lookback: int | None) -> pd.DataFrame:
    quarters = sorted(t.q.unique())
    start = pd.Period("2023Q1")
    rows = []
    for q in quarters:
        if q < start:
            continue
        past = [p for p in quarters if p < q]
        if lookback is not None:
            past = past[-lookback:]
        tr = t[t.q.isin(past)]
        best, best_net = None, -np.inf
        for name, flt in MENU.items():
            sel = tr[np.asarray(flt(tr), bool)]
            if len(sel) >= 30 and sel.net.sum() > best_net:
                best, best_net = name, sel.net.sum()
        cur = t[t.q == q]
        if best is None or pf(tr[np.asarray(MENU[best](tr), bool)].net) < 1.0:
            rows.append({"q": str(q), "pick": "SIT OUT", "n": 0, "net": 0.0, "static_F1": cur[cur.dte != 0].net.sum()})
            continue
        sel = cur[np.asarray(MENU[best](cur), bool)]
        rows.append({"q": str(q), "pick": best, "n": len(sel), "net": round(sel.net.sum()),
                     "pf": round(pf(sel.net), 2), "static_F1": round(cur[cur.dte != 0].net.sum())})
    return pd.DataFrame(rows)


def summary(name: str, w: pd.DataFrame, t: pd.DataFrame) -> None:
    eq = w.net.cumsum()
    print(f"\n== {name}: total {w.net.sum():,.0f}  trades {w.n.sum()}  losing quarters "
          f"{(w.net < 0).sum()}/{len(w)}  worst quarter {w.net.min():,.0f}  maxDD(quarterly) {(eq - eq.cummax()).min():,.0f}")
    print(f"   static F1 same quarters: total {w.static_F1.sum():,.0f}  losing quarters {(w.static_F1 < 0).sum()}/{len(w)}")


if __name__ == "__main__":
    t = trades()
    print("per-filter, whole IS+VAL (for reference only, NOT used for selection):")
    for name, flt in MENU.items():
        s = t[np.asarray(flt(t), bool)].net
        print(f"  {name:22s} n={len(s):4d} net={s.sum():9,.0f} pf={pf(s):.2f}")
    for name, lb in (("PRE-REGISTERED: trailing 4 quarters", 4), ("sensitivity: expanding", None)):
        w = walk(t, lb)
        print(w.to_string(index=False))
        summary(name, w, t)
