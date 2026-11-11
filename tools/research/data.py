"""Research data: Dhan 1m NIFTY + INDIA VIX bars (logs/research/raw) -> clean IST frames.

Research only -- nothing here is imported by the framework or the monitor.
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

import pandas as pd

RAW = Path(__file__).resolve().parents[2] / "logs" / "research" / "raw"
CACHE = RAW.parent / "cache"


def _load(name: str) -> pd.DataFrame:
    frames = []
    for f in sorted(RAW.glob(f"{name}_*.json")):
        j = json.loads(f.read_text())
        if not j.get("timestamp"):
            continue
        frames.append(pd.DataFrame({k: j[k] for k in ("timestamp", "open", "high", "low", "close")}))
    df = pd.concat(frames).drop_duplicates("timestamp", keep="last")
    df["ts"] = pd.to_datetime(df.timestamp, unit="s", utc=True).dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
    df = df.drop(columns="timestamp").set_index("ts").sort_index()
    t = df.index.time
    df = df[(t >= pd.Timestamp("09:15").time()) & (t <= pd.Timestamp("15:29").time())]
    return df.astype(float)


@lru_cache(maxsize=1)
def bars() -> pd.DataFrame:
    """1m bars, bar-open stamped: o h l c (NIFTY) + vix (VIX close, ffilled within the day)."""
    CACHE.mkdir(exist_ok=True)
    pq = CACHE / "bars.parquet"
    newest = max(f.stat().st_mtime for f in RAW.glob("*.json"))
    if pq.exists() and pq.stat().st_mtime > newest:
        return pd.read_parquet(pq)
    n = _load("nifty").rename(columns={"open": "o", "high": "h", "low": "l", "close": "c"})
    try:
        v = _load("vix")["close"].rename("vix")
        n = n.join(v, how="left")
        n["vix"] = n.groupby(n.index.date)["vix"].ffill().bfill()
    except ValueError:  # no vix files yet
        n["vix"] = float("nan")
    n["day"] = pd.to_datetime(n.index.date)
    # drop days with too few bars (muhurat / data gaps)
    cnt = n.groupby("day").size()
    n = n[n.day.isin(cnt[cnt >= 300].index)]
    n.to_parquet(pq)
    return n


def expiry_for(d: date, trading_days: set[date]) -> date:
    """Nearest NIFTY weekly expiry on/after d: Thursday until 2025-08-28, Tuesday from 2025-09-01.
    A holiday moves it to the previous trading day."""
    wd = 3 if d < date(2025, 9, 1) else 1
    k = (wd - d.weekday()) % 7
    e = d + timedelta(days=k)
    while e not in trading_days and e > d:
        e -= timedelta(days=1)
    if e < d:  # cannot happen, defensive
        e = d
    return e
