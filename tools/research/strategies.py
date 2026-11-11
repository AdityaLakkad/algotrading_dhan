"""Candidate long-option intraday strategies (signals on the NIFTY index, 1m bars).

S1 orb        Opening-range breakout (Crabel 1990; Zarattini & Aziz 2023, "Can day trading
              really be profitable?" ORB on QQQ/TQQQ). Buy CE above the first-N-minute high,
              PE below its low; stop at the opposite edge or a fraction of it; trail / R-target.
S2 noise      Noise-boundary intraday momentum (Zarattini, Aziz & Barbon 2024, "Beat the Market:
              an effective intraday momentum strategy for SPY"). Bands = open * (1 +/- sigma_move(t)),
              checked on a 30-min grid; exit when price falls back inside max(band, VWAP).
S3 lasthalf   Market intraday momentum (Gao, Han, Li & Zhou 2018, JFE): the first-half-hour
              return predicts the last half hour. Enter ~14:50 in the direction of the day.
"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import date

import numpy as np
import pandas as pd

from engine import Signal

T0 = 9 * 60 + 15


def _m(df: pd.DataFrame) -> np.ndarray:
    return (df.index.hour * 60 + df.index.minute).to_numpy() - T0


def orb(n_min: int = 15, last_entry: int = 13 * 60, stop_frac: float = 1.0, target_r: float | None = None,
        trail_r: float | None = None, exit_hhmm: int = 15 * 60 + 15, both_sides: bool = False,
        buf: float = 0.0, min_or: float = 0.0, max_or: float = 9.0):
    def strat(day: date, df: pd.DataFrame, f: dict) -> Iterator[Signal]:
        m = _m(df)
        c, h, l = df.c.to_numpy(), df.h.to_numpy(), df.l.to_numpy()
        orr = m < n_min
        if orr.sum() < n_min - 2:
            return
        hi, lo = h[orr].max(), l[orr].min()
        rng = hi - lo
        rel = rng / c[0]
        if not (min_or <= rel <= max_or):
            return
        exit_by = int(np.searchsorted(m, exit_hhmm - T0)) - 1
        fired = set()
        for i in range(int(orr.sum()), len(df) - 1):
            if m[i] > last_entry - T0:
                break
            up, dn = c[i] > hi + buf * rng, c[i] < lo - buf * rng
            for call, go in ((True, up), (False, dn)):
                if not go or call in fired or (fired and not both_sides):
                    continue
                fired.add(call)
                risk = stop_frac * rng
                stop = c[i] - risk if call else c[i] + risk
                tgt = None if target_r is None else (c[i] + target_r * risk if call else c[i] - target_r * risk)
                yield Signal(i, call, stop=stop, target=tgt, trail=None if trail_r is None else trail_r * risk,
                             exit_by=exit_by, tag=f"orb{n_min}")
    return strat


def noise(sig_by_day: pd.DataFrame, mult: float = 1.0, grid: int = 30, first: int = 30,
          last_entry: int = 14 * 60 + 30, exit_hhmm: int = 15 * 60 + 15, use_vwap: bool = True,
          gap_adj: bool = True, stop_mult: float | None = None):
    def strat(day: date, df: pd.DataFrame, f: dict) -> Iterator[Signal]:
        dd = pd.Timestamp(day)
        if dd not in sig_by_day.index:
            return
        sig = sig_by_day.loc[dd]
        if sig.isna().all():
            return
        m = _m(df)
        o0 = df.o.iloc[0]
        c = df.c.to_numpy()
        tp = ((df.h + df.l + df.c) / 3).to_numpy()
        vwap = np.cumsum(tp) / np.arange(1, len(tp) + 1)  # index has no volume: equal-weight typical price
        pc = f["prev_close"]
        up_ref = max(o0, pc) if gap_adj else o0
        dn_ref = min(o0, pc) if gap_adj else o0
        s = np.array([sig.get(int(x), np.nan) for x in m]) * mult
        ub, lb = up_ref * (1 + s), dn_ref * (1 - s)
        exit_by = int(np.searchsorted(m, exit_hhmm - T0)) - 1
        for i in range(len(df) - 1):
            if m[i] < first or (m[i] + 1) % grid != 0:  # bar closing on the grid
                continue
            if m[i] > last_entry - T0:
                break
            if not np.isfinite(ub[i]):
                continue
            for call, go in ((True, c[i] > ub[i]), (False, c[i] < lb[i])):
                if not go:
                    continue
                if call:
                    def ex(k: int, ck: float, ub=ub, vwap=vwap) -> bool:
                        lvl = max(ub[k], vwap[k]) if use_vwap else ub[k]
                        return (m[k] + 1) % grid == 0 and ck < lvl
                else:
                    def ex(k: int, ck: float, lb=lb, vwap=vwap) -> bool:
                        lvl = min(lb[k], vwap[k]) if use_vwap else lb[k]
                        return (m[k] + 1) % grid == 0 and ck > lvl
                stop = None
                if stop_mult is not None:
                    band = (ub[i] - up_ref) if call else (dn_ref - lb[i])
                    stop = c[i] - stop_mult * band if call else c[i] + stop_mult * band
                yield Signal(i, call, stop=stop, exit_by=exit_by, exit_fn=ex, tag="noise")
    return strat


def lasthalf(entry_hhmm: int = 14 * 60 + 50, exit_hhmm: int = 15 * 60 + 20, signal: str = "day",
             min_move: float = 0.0):
    def strat(day: date, df: pd.DataFrame, f: dict) -> Iterator[Signal]:
        m = _m(df)
        c = df.c.to_numpy()
        i = int(np.searchsorted(m, entry_hhmm - T0)) - 1
        j = int(np.searchsorted(m, exit_hhmm - T0)) - 1
        if i <= 30 or j <= i:
            return
        if signal == "first30":
            r = c[29] / f["prev_close"] - 1
        else:
            r = c[i] / f["prev_close"] - 1
        if abs(r) < min_move:
            return
        yield Signal(i, r > 0, exit_by=j, tag=f"last_{signal}")
    return strat
