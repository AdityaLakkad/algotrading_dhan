"""Counterfactual exits on the IOF ENTER scans the monitor logged (Oct-Nov 2026).

Hypothesis generator only: 28 days, one regime, option model calibrated on the same days.
Uses the research engine (next-bar fill, stop-first, full costs, slippage 0.75/side), 10 lots.
"""
import glob

import numpy as np
import pandas as pd

import engine
import study
from engine import Signal

b, f, prof = study.setup()
bs = pd.concat([pd.read_csv(x) for x in sorted(glob.glob(
    "/home/traderAD/algotrading_dhan/logs/streamlit/*/iof_both_sides_*.csv"))], ignore_index=True)
bs["ts"] = pd.to_datetime(bs.ts_ist)
bs = bs.drop_duplicates("ts").reset_index(drop=True)
ent = bs[(bs.verdict == "ENTER") & bs.chosen_side.isin(["CE", "PE"])].copy()
ent["adjmax"] = ent[["ce_adj", "pe_adj"]].max(axis=1)
ent = ent[ent.ts.dt.time <= pd.Timestamp("15:15").time()].reset_index(drop=True)
# per 1 lot (engine.QTY = 65); scale x10 for the ladder's base size

EXITS = ["ladder-like +3/-8 premium (no adds)", "hold 15", "hold 30", "hold 60", "stop -16pt, hold 60m",
         "stop -16pt, target +30pt, 60m", "stop -16pt, trail 15pt, to 15:15"]


def mk(kind, min_adj=0):
    sub = ent[ent.adjmax >= min_adj]
    by = {d: g for d, g in sub.groupby(sub.ts.dt.normalize())}

    def strat(day, df, feat):
        g = by.get(pd.Timestamp(day))
        if g is None:
            return
        exit_by = int(np.searchsorted(df.index, pd.Timestamp(f"{day} 15:15"))) - 1
        for r in g.itertuples():
            i = int(np.searchsorted(df.index, r.ts)) - 1  # 1m bar that closed at the scan time
            if i < 0 or i >= len(df) - 2:
                continue
            call = r.chosen_side == "CE"
            s, sg = df.c.iloc[i], (1 if call else -1)
            if kind.startswith("ladder-like"):  # +3 / -8 premium ~ +6 / -16 index at delta 0.5
                yield Signal(i, call, stop=s - sg * 16, target=s + sg * 6, exit_by=exit_by, tag=kind)
            elif kind.startswith("hold"):
                yield Signal(i, call, exit_by=min(i + int(kind.split()[1]), exit_by), tag=kind)
            elif kind == "stop -16pt, hold 60m":
                yield Signal(i, call, stop=s - sg * 16, exit_by=min(i + 60, exit_by), tag=kind)
            elif kind == "stop -16pt, target +30pt, 60m":
                yield Signal(i, call, stop=s - sg * 16, target=s + sg * 30, exit_by=min(i + 60, exit_by), tag=kind)
            elif kind == "stop -16pt, trail 15pt, to 15:15":
                yield Signal(i, call, stop=s - sg * 16, trail=15, exit_by=exit_by, tag=kind)
    return strat


rows = []
for kind in EXITS:
    for ma in (0, 21):
        t = engine.run(b, f, mk(kind, ma), slip=0.75, start="2026-10-01")
        if t.empty:
            continue
        s = engine.stats(t)
        rows.append({"exit": kind, "adj>=": ma, **{k: s[k] for k in ("n", "win%", "avg", "total", "pf", "maxDD")},
                     "gross": round(t.gross.sum()), "costs": round(t.cost.sum()),
                     "days+": f"{(t.groupby('day').net.sum() > 0).sum()}/{t.day.nunique()}"})
print(pd.DataFrame(rows).to_string())
