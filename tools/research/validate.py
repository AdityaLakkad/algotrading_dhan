"""Pre-registered variants (fixed from IS on 2026-11-09, before VAL was run), scored on IS and VAL."""
import sys
import pandas as pd
import study, engine, strategies as S, data

VARIANTS = {
    "A base (vwap, stop1)":            lambda t: t,
    "B no expiry day":                 lambda t: t[t.dte != 0],
    "C B + VIX pct >= 0.5":            lambda t: t[(t.dte != 0) & (t.vix_pct >= 0.5)],
    "D B + rv10 >= 0.12":              lambda t: t[(t.dte != 0) & (t.rv10 >= 0.12)],
    "E B + VIX >= 15":                 lambda t: t[(t.dte != 0) & (t.vix_open >= 15)],
}
b, f, prof = study.setup()
rows = []
for per in sys.argv[1:] or ["IS", "VAL"]:
    a, z = study.PERIODS[per]
    for strat_name, st in (("vwap", S.noise(prof, 1.0, use_vwap=True, stop_mult=1.0)),
                           ("band", S.noise(prof, 1.0, use_vwap=False, stop_mult=1.0))):
        t = engine.run(b, f, st, start=a, end=z)
        t.to_parquet(data.RAW.parent / f"noise_{strat_name}_{per}.parquet")
        for name, flt in VARIANTS.items():
            s = engine.stats(flt(t))
            rows.append({"period": per, "exit": strat_name, "variant": name, **s})
            print(rows[-1], flush=True)
r = pd.DataFrame(rows)
print(r.drop(columns=["avg_win", "avg_loss"]).to_string())
r.to_csv(data.RAW.parent / "validate.csv", index=False)
