"""Execution-economics checks on noise momentum, no expiry day (pre-registered 2026-11-11)."""
import pandas as pd
import study, engine, strategies as S

b, f, prof = study.setup()
rows = []
for per in ("IS", "VAL"):
    a, z = study.PERIODS[per]
    for label, slip, itm, grid in (("base ATM slip0.75 grid30", 0.75, 0, 30), ("slip 0.5", 0.5, 0, 30),
                                   ("slip 1.5", 1.5, 0, 30), ("ITM-1", 0.75, 1, 30),
                                   ("grid 60", 0.75, 0, 60), ("ITM-1 grid 60", 0.75, 1, 60)):
        engine.STRIKE_STEPS_ITM = itm
        t = engine.run(b, f, S.noise(prof, 1.0, grid=grid, use_vwap=True, stop_mult=1.0), slip=slip, start=a, end=z)
        t = t[t.dte != 0]
        rows.append({"period": per, "variant": label, **engine.stats(t), "gross": round(t.gross.sum()),
                     "costs": round(t.cost.sum()), "p_in": round(t.p_in.mean())})
        print(rows[-1], flush=True)
engine.STRIKE_STEPS_ITM = 0
print(pd.DataFrame(rows).drop(columns=["avg_win", "avg_loss", "sharpe"]).to_string())
