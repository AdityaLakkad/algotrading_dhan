"""Regime breakdown of one strategy's trades over a period (default: IS)."""
import sys
import numpy as np, pandas as pd
import study, engine, strategies as S, data

b, f, prof = study.setup()
a, z = study.PERIODS[sys.argv[1] if len(sys.argv) > 1 else "IS"]
t = engine.run(b, f, S.noise(prof, mult=1.0, use_vwap=True, stop_mult=1.0), start=a, end=z)
t.to_parquet(data.RAW.parent / f"noise_base_{sys.argv[1] if len(sys.argv)>1 else 'IS'}.parquet")
print(engine.stats(t))
t["absgap"] = t.gap.abs()
t["with_trend"] = np.where(t.call, t.trend20 > 0, t.trend20 < 0)
t["with_gap"] = np.where(t.call, t.gap > 0, t.gap < 0)
t["hour"] = pd.to_datetime(t.entry_ts).dt.hour
t["side"] = np.where(t.call, "CE", "PE")
def show(col, q=None):
    x = pd.qcut(t[col], q, duplicates="drop") if q else t[col]
    g = t.groupby(x, observed=True).net
    print(f"\n-- {col}"); print(pd.DataFrame({"n": g.size(), "avg": g.mean().round(0), "total": g.sum().round(0),
          "win%": (g.apply(lambda s: (s > 0).mean() * 100)).round(1),
          "pf": g.apply(lambda s: s[s > 0].sum() / max(-s[s <= 0].sum(), 1)).round(2)}).to_string())
for c in ("vix_open", "vix_pct", "vix_chg", "vrp", "rv10", "absgap", "prev_rng", "trend20"):
    show(c, 4)
for c in ("dte", "dow", "side", "with_trend", "with_gap", "hour", "why"):
    show(c)
