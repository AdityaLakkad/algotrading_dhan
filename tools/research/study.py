"""Research driver: periods, parameter sweeps, regime breakdowns.

Periods (fixed BEFORE looking at results):
  IS   in-sample   2022-01-01 .. 2024-06-30   design + parameter choice
  VAL  validation  2024-07-01 .. 2025-08-31   pick among IS survivors
  OOS  holdout     2025-09-01 .. 2026-11-09   touched ONCE, at the end (Tuesday-expiry era)
"""
from __future__ import annotations

import itertools
import sys

import pandas as pd

import calibrate
import data
import engine
import features
import options
import strategies as S

PERIODS = {"IS": ("2022-01-01", "2024-06-30"), "VAL": ("2024-07-01", "2025-08-31"),
           "OOS": ("2025-09-01", "2026-11-09")}


def setup():
    b = data.bars()
    kd = calibrate.main()
    options.K_BY_DTE.update(kd)
    f = features.build(b)
    prof = features.move_profile(b)
    return b, f, prof


def sweep(b, f, prof, period: str = "IS", slip: float = 0.75) -> pd.DataFrame:
    a, z = PERIODS[period]
    rows = []
    cands = []
    for n, sf, tr, tg in itertools.product((15, 30), (0.5, 1.0), (None, 0.5, 1.0), (None, 2.0, 3.0)):
        if tr is not None and tg is not None:
            continue
        cands.append((f"orb n={n} stop={sf} trail={tr} tgt={tg}", S.orb(n, stop_frac=sf, trail_r=tr, target_r=tg)))
    for mult, vw, sm in itertools.product((0.8, 1.0, 1.25), (True, False), (None, 1.0)):
        cands.append((f"noise mult={mult} vwap={vw} stop={sm}", S.noise(prof, mult=mult, use_vwap=vw, stop_mult=sm)))
    for sg, mm in itertools.product(("day", "first30"), (0.0, 0.003)):
        cands.append((f"last sig={sg} min={mm}", S.lasthalf(signal=sg, min_move=mm)))
    for name, st in cands:
        t = engine.run(b, f, st, slip=slip, start=a, end=z)
        rows.append({"cand": name, **engine.stats(t)})
        print(rows[-1], flush=True)
    return pd.DataFrame(rows).sort_values("sharpe", ascending=False)


if __name__ == "__main__":
    b, f, prof = setup()
    res = sweep(b, f, prof, sys.argv[1] if len(sys.argv) > 1 else "IS")
    print(res.to_string())
    res.to_csv(data.RAW.parent / f"sweep_{sys.argv[1] if len(sys.argv) > 1 else 'IS'}.csv", index=False)
