"""Hold-book parameter grid on the logged ENTER scans (F-126 follow-up). 1 lot, model premia, slip 0.75/side.
Premium stop -> index stop at delta 0.5 (premium 8 ~ index 16). 23 days: look for a plateau, not a peak."""
import numpy as np
import pandas as pd

import engine
from engine import Signal
import ladder_exits as L  # loads bars, features, ENTER scans

rows = []
import sys
HOLDS = tuple(int(x) for x in (sys.argv[1].split(",") if len(sys.argv) > 1 else "30,45,60,90".split(",")))
STOPS = (8, 12)
for prem_stop in (6, 8, 12, None) if len(sys.argv) < 2 else STOPS:
    for hold in HOLDS:
        for ma in ((0, 18, 21) if len(sys.argv) < 2 else (0, 21)):
            sub = L.ent[L.ent.adjmax >= ma]
            by = {d: g for d, g in sub.groupby(sub.ts.dt.normalize())}

            def strat(day, df, feat, by=by, hold=hold, prem_stop=prem_stop):
                g = by.get(pd.Timestamp(day))
                if g is None:
                    return
                eb = int(np.searchsorted(df.index, pd.Timestamp(f"{day} 15:15"))) - 1
                for r in g.itertuples():
                    i = int(np.searchsorted(df.index, r.ts)) - 1
                    if i < 0 or i >= len(df) - 2:
                        continue
                    call = r.chosen_side == "CE"
                    s, sg = df.c.iloc[i], (1 if call else -1)
                    stop = None if prem_stop is None else s - sg * 2 * prem_stop
                    yield Signal(i, call, stop=stop, exit_by=min(i + hold, eb))
            t = engine.run(L.b, L.f, strat, slip=0.75, start="2026-10-01")
            s = engine.stats(t)
            rows.append({"stop": prem_stop, "hold": hold, "adj>=": ma, "n": s["n"], "net": s["total"], "pf": s["pf"],
                         "maxDD": s["maxDD"], "worst_day": round(t.groupby("day").net.sum().min()),
                         "days+": f"{(t.groupby('day').net.sum() > 0).sum()}/{t.day.nunique()}"})
r = pd.DataFrame(rows)
print(r.to_string())
