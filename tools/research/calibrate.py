"""Calibrate sigma = k(dte) * VIX against REAL premia the monitor logged (Oct-Nov 2026).

Source: logs/streamlit/<day>/iof_run_<day>.log scan events (spot, trade_strike, trade_ltp,
chosen) + iof_both_sides (dte), VIX from the 1m research bars at the scan minute.
Prints k by dte and the model's error on premium LEVEL and on 5-minute premium CHANGES.
"""
from __future__ import annotations

import glob
import json
import math

import numpy as np
import pandas as pd

import data
import options

ROOT = data.RAW.parents[1]


def observations() -> pd.DataFrame:
    rows = []
    for f in sorted(glob.glob(str(ROOT / "streamlit" / "*" / "iof_run_*.log"))):
        for line in open(f):
            try:
                j = json.loads(line)
            except ValueError:
                continue
            if j.get("event") != "scan" or not j.get("trade_ltp") or not j.get("trade_strike"):
                continue
            rows.append({"ts": pd.Timestamp(j["scheduled"][:19]), "spot": j["spot"], "strike": j["trade_strike"],
                         "ltp": j["trade_ltp"], "call": j["chosen"] == "CE"})
    o = pd.DataFrame(rows).drop_duplicates("ts")
    dte = []
    for f in sorted(glob.glob(str(ROOT / "streamlit" / "*" / "iof_both_sides_*.csv"))):
        b = pd.read_csv(f, usecols=["ts_ist", "dte"])
        dte.append(b)
    d = pd.concat(dte)
    d["ts"] = pd.to_datetime(d.ts_ist)
    return o.merge(d[["ts", "dte"]], on="ts", how="inner")


def implied_k(row, vix: float) -> float | None:
    mins = row.ts.hour * 60 + row.ts.minute
    t = max(options.minutes_to_expiry(mins, int(row.dte)), 1.0) / options.MIN_PER_YEAR
    lo, hi = 0.01, 3.0
    if options.bs(row.spot, row.strike, t, hi, row.call) < row.ltp:
        return None
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if options.bs(row.spot, row.strike, t, mid, row.call) < row.ltp:
            lo = mid
        else:
            hi = mid
    return (0.5 * (lo + hi)) / (vix / 100)


def main() -> dict[int, float]:
    o = observations()
    vix = data.bars()["vix"]
    o["vix"] = o.ts.map(lambda t: vix.asof(t - pd.Timedelta(minutes=1)))
    o = o[o.vix > 0]
    o["k"] = [implied_k(r, r.vix) for r in o.itertuples()]
    o = o.dropna(subset=["k"])
    k = o.groupby("dte").k.median()
    print("observations", len(o), "days", o.ts.dt.date.nunique())
    print(o.groupby("dte").k.describe(percentiles=[.1, .5, .9]).round(2))
    kd = {int(d): float(v) for d, v in k.items()}
    for d in range(0, 7):  # no observations for a dte (e.g. 2): interpolate between neighbours
        if d not in kd:
            lo = max((x for x in kd if x < d), default=None)
            hi = min((x for x in kd if x > d), default=None)
            if lo is not None and hi is not None:
                kd[d] = kd[lo] + (kd[hi] - kd[lo]) * (d - lo) / (hi - lo)
    options.K_BY_DTE.clear()
    options.K_BY_DTE.update(kd)
    o["model"] = [options.premium(r.spot, r.strike, r.call, r.vix, int(r.dte), r.ts.hour * 60 + r.ts.minute)
                  for r in o.itertuples()]
    o["err%"] = 100 * (o.model / o.ltp - 1)
    print("level error % by dte (median, p10, p90):")
    print(o.groupby("dte")["err%"].quantile([.1, .5, .9]).unstack().round(1))
    # 5-minute changes on the same contract
    o = o.sort_values("ts")
    same = (o.strike == o.strike.shift()) & (o.call == o.call.shift()) & \
           ((o.ts - o.ts.shift()) == pd.Timedelta(minutes=5))
    ch = pd.DataFrame({"real": (o.ltp - o.ltp.shift())[same], "model": (o.model - o.model.shift())[same]})
    corr = ch.corr().iloc[0, 1]
    beta = (ch.real * ch.model).sum() / (ch.model ** 2).sum()
    print(f"5m premium changes: n={len(ch)} corr={corr:.3f} real~{beta:.2f}*model "
          f"mean|err|={np.mean(np.abs(ch.real - ch.model)):.2f} pts mean|real|={ch.real.abs().mean():.2f}")
    return kd


if __name__ == "__main__":
    print(main())
