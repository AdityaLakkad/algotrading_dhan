"""Daily regime features, each known BEFORE or AT the day's open (no look-ahead).

Columns (index = day):
  gap          open / prev close - 1
  prev_ret     prev close / prev-prev close - 1
  prev_rng     prev day (high-low)/close
  rv10, rv20   annualised realised vol of daily close returns (to prev close)
  vix_open     VIX at 09:15 (first bar close)
  vix_chg      vix_open / prev VIX close - 1
  vix_pct      percentile of vix_open within the trailing 250 days
  vrp          vix_open/100 - rv10   (implied minus realised)
  trend20      prev close / SMA20(prev closes) - 1
  trend50      prev close / SMA50 - 1
  dow          weekday 0..4
  prev_close
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def daily(bars: pd.DataFrame) -> pd.DataFrame:
    g = bars.groupby("day")
    d = pd.DataFrame({"o": g.o.first(), "h": g.h.max(), "l": g.l.min(), "c": g.c.last(),
                      "vix_first": g.vix.first(), "vix_last": g.vix.last()})
    return d


def build(bars: pd.DataFrame) -> pd.DataFrame:
    d = daily(bars)
    pc = d.c.shift(1)
    r = np.log(d.c / d.c.shift(1))
    f = pd.DataFrame(index=d.index)
    f["prev_close"] = pc
    f["gap"] = d.o / pc - 1
    f["prev_ret"] = pc / pc.shift(1) - 1
    f["prev_rng"] = (d.h - d.l).shift(1) / pc
    f["rv10"] = r.shift(1).rolling(10).std() * np.sqrt(250)
    f["rv20"] = r.shift(1).rolling(20).std() * np.sqrt(250)
    f["vix_open"] = d.vix_first
    f["vix_chg"] = d.vix_first / d.vix_last.shift(1) - 1
    f["vix_pct"] = d.vix_first.rolling(250, min_periods=60).apply(lambda x: (x[:-1] < x[-1]).mean(), raw=True)
    f["vrp"] = d.vix_first / 100 - f.rv10
    f["trend20"] = pc / pc.rolling(20).mean() - 1
    f["trend50"] = pc / pc.rolling(50).mean() - 1
    f["dow"] = d.index.dayofweek
    return f.dropna(subset=["prev_close", "rv20"])


def move_profile(bars: pd.DataFrame, lookback: int = 14) -> pd.DataFrame:
    """sigma_move[day, minute] = mean over the PREVIOUS `lookback` days of |close(m)/open - 1|
    (Zarattini-Aziz-Barbon 2024 noise boundary). Index = day, columns = minute-of-session."""
    b = bars.copy()
    b["m"] = (b.index.hour * 60 + b.index.minute) - (9 * 60 + 15)
    op = b.groupby("day").o.transform("first")
    b["mv"] = (b.c / op - 1).abs()
    piv = b.pivot_table(index="day", columns="m", values="mv")
    return piv.shift(1).rolling(lookback, min_periods=lookback).mean()
