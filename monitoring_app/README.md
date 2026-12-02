# IOF Live Monitor

A Streamlit app that computes the IOF v2 CE/PE score and verdict **live** from
Dhan data, and keeps a full record of today's evaluations.

**Paper trading (F-120).** The "Paper trading" screen runs the averaging
ladder on simulated fills: a scan at every 5 minutes from 09:30 to 15:25, an
ENTER opens the `ladder.strike_selection` leg (atm), target avg+3 / stop avg−8 checked on every tick,
3 averages, the 4th stop closes, no new entry after 15:15, everything closed at 15:25. Logs go to `../logs/streamlit/<YYYYMMDD>/`
in the framework's formats: `iof_signals_<day>.csv`, `iof_both_sides_<day>.csv`,
`iof_ladder_<day>.csv`, `iof_run_<day>.log`, plus `iof_trades_<day>.csv`: one row per closed trade with
`max_upside_rupees` (>= 0) and `max_drawdown_rupees` (<= 0), the best and worst unrealized P&L of the whole
position (averages included) from entry until target / final stop / EOD. Exit ticks are marked at the fill
price. A trade restored after an app restart has `excursion_complete=0`. Flat files from before the dated
folders are moved into the day's folder on start. An open position survives an app
restart (rebuilt from the ladder CSV). Settings: `MONITOR_PAPER` (1),
`MONITOR_PAPER_TARGET` (3), `MONITOR_PAPER_STOP` (8), `MONITOR_PAPER_MAX_ADDS`
(3), `MONITOR_PAPER_LOTS` (0 = `ladder.lots`), `MONITOR_PAPER_LAST_ENTRY` (15:15), `MONITOR_PAPER_EOD` (15:25),
`MONITOR_PAPER_LOG_DIR`.

**Hold book (F-126, 2026-11-11).** A second paper book beside the unchanged ladder, on the same
ENTER scans and the same leg: bought at the ASK, sold at the BID, no averaging; exit when the bid is
`MONITOR_HOLD_STOP` (8) below the entry, `MONITOR_HOLD_MINUTES` (120) after entry, or EOD. Each trade
records bid/ask P&L, what an LTP fill would have shown, and charges (brokerage, STT, exchange, SEBI,
stamp, GST) -> `net_rupees`. Logs: `../logs/streamlit/<YYYYMMDD>/hold/iof_hold_{events,trades,run}_<day>.*`.
Screen: "Hold book". Lots: `MONITOR_HOLD_LOTS` (0 = `ladder.lots`).

**Split mode (F-122, 2026-10-19).** The pure-trailing book was removed on 2026-11-09 (operator);
only the ladder runs.

Split mode is four processes joined by a local WebSocket hub on
`127.0.0.1:MONITOR_HUB_PORT` (8765), so data and execution are independent.

| process | command | does |
|---|---|---|
| data service | `python data_service.py` | Dhan feed, chain, candles, baseline, scoring, the 5m scan; publishes scans, ticks, market state |
| hold executor | `python executor.py hold` | the hold book (F-126) |
| ladder executor | `python executor.py ladder` | the averaging ladder book above (rule unchanged); also writes signals / both_sides |
| UI | `MONITOR_MODE=split python serve.py` | Streamlit, mirrors the hub (read-only) |

`./run_split.sh` starts all four in tmux session `iofmon` (one window each, each restarted if it
dies; an open position is rebuilt from its CSV). `restart.sh` (cron, 08:00) now starts split mode;
`MONITOR_MODE=single ./restart.sh` brings back the old one-process monitor (ladder only).
An executor that loses the hub, or hears no heartbeat for 5 s, treats it as a feed loss (GAP row,
new entries refused). A client too slow to keep up is disconnected, never allowed to stall the data service.
Settings: `MONITOR_MODE` (single), `MONITOR_HUB_PORT` (8765).

**No orders.** No code in this app can place an order, and it doesn't
touch the trading framework. It never imports `algoframework`, runs in its own
virtualenv and process, and only *reads* two files from the repo:
`config/framework.yaml` (the thresholds) and `.dhan_env` (credentials).

```bash
./monitoring_app/run.sh            # http://localhost:8501  (MONITOR_PORT to change)
```

## Screens

**Analysis** (historical, read-only): pick a day (from `logs/streamlit/<YYYYMMDD>/` only). Signals (CE/PE score per scan, spot with
ladder events, scan table with drill-down into the 12 dimensions), Trades & P&L (per-trade drawdown-to-upside
range, cumulative P&L), Cumulative (date range or max history: P&L, win rate, profit factor, equity drawdown), **Verify** (do the signal, both-sides, ladder and trades files agree; are levels
and P&L consistent with the rule), and the raw files. Stray non-log lines in a file are skipped and counted.

**Live** (refreshes every second)
- Feed health: WebSocket state, ticks/s, how old the chain/candle data is, how long an evaluation takes, and the baseline status.
- Verdict card showing TAKE / LOG-ONLY / WATCH / SKIP (a regime-C sit-out shows as SKIP), the chosen side, adj, tier, lots, regime and every reason.
- Market KPIs: spot, VIX, ATM, expiry/DTE, PCR, max pain, the CE−PE spread, and the shadow weighted score.
- CE and PE side by side: all 12 dimensions with score, max and note; raw, cluster discount and adj; hard skips; and every input that was scored (LTP, OI and their changes, volume, vol velocity, IV and its change vs the baseline, delta, bid/ask).
- Anti-traps AT1–AT7, risk / DQ / context flags, conviction threshold, spread-rule status, native targets, and the AT5 trigger.
- TradingView Lightweight Charts: score flow (CE adj, PE adj, spread, band lines, verdict-change markers), spot and VIX, and ATM premiums.
- Live tick tape from the WebSocket, plus a log of verdict changes.

**Today's history**
- Every evaluation saved today, every 5 s plus every verdict change, with every value and the verdict for each.
- Filter by time window and decision, or show only the changes. Summary metrics.
- Score chart for the whole day, decision timeline, spot/VIX, premiums, and a per-dimension heatmap.
- A full table with selectable column groups (verdict, market, CE/PE scores, CE/PE inputs, notes, targets), CSV download, and a per-evaluation drill-down.
- At start-up and at midnight, **files from any other day are deleted**, so each trading day starts fresh.

## How the data flows

One asyncio loop runs in a background thread and runs these tasks concurrently:

| task | source | what it provides |
|---|---|---|
| feed | Dhan WebSocket, FULL mode | LTP, volume, OI and top-of-book for the ATM ±10 strikes (CE+PE), NIFTY spot, India VIX |
| chain | `POST /v2/optionchain` about every 3 s (Dhan's cap) | IV and delta (not in the WS feed), full-chain OI for PCR and max pain, security IDs |
| candles | `/v2/charts/intraday`, 4 fetched concurrently | 5m bars for the index, VIX, ATM CE and ATM PE (D9, AT6, AT7, targets) |
| baseline | daily + intraday history, once a day from 09:15 | IV at the open, yesterday's H/L/C, hv30, VIX prev, locked regime |
| score | — | re-evaluates every second; each cycle runs the 24 dimension calls (12 per side) concurrently |

When both sources have a field, the newest value wins. A REST payload is timed from when its request was *sent*, so a slow chain poll can't overwrite a newer tick.
When a scorer input is missing, it's scored the same way the strategy scores it (0 or neutral), and the UI names what was missing.

## Parity with the strategy

`monitor/scoring.py` is its own code, but it implements the same rules and reads the same numbers.
`tests/test_parity.py` runs 7,000 randomized market states through both this scorer and the strategy's `run_signal`, and requires every dimension score, veto, anti-trap, tier, verdict, lot count, reason and target to match.
The strategy is imported by that test only, as the oracle to check against.

```bash
cd monitoring_app && ../.venv/bin/python -m pytest tests -q
```

If the strategy's rules change, this test fails until the monitor is updated to match.

## Settings (environment variables)

| var | default | |
|---|---|---|
| `MONITOR_PORT` | 8501 | |
| `MONITOR_SCORE_EVERY_S` | 1.0 | how often the verdict is re-evaluated |
| `MONITOR_HISTORY_EVERY_S` | 5.0 | how often a row is saved (verdict changes are always saved) |
| `MONITOR_WS_WIDTH` | 10 | strikes each side of ATM subscribed on the WebSocket |
| `MONITOR_BASELINE_SOURCE` | `own` | `framework` reuses the paper runner's `state/session_<day>.json` (read-only) |
| `MONITOR_PARAMS_FILE` | `../config/framework.yaml` | |
| `MONITOR_DATA_DIR` | `./data` | |

## Differences from the paper runner (by design)

- **Cadence.** The runner scores on 5-minute boundaries; the monitor scores every second. Between boundaries it sees a fresher spot, LTP, OI and VIX, so its verdict can change mid-bar. The 5m-candle inputs (D9, AT6, AT7) still use closed bars only.
- **Baseline.** If the monitor starts after 09:30, its IV baseline is taken at that moment and marked **LATE**, so D1 won't match the runner. Set `MONITOR_BASELINE_SOURCE=framework` to use the runner's baseline.

## Open questions (not yet verified during market hours)

- **WS vs REST units for volume and OI.** Both are assumed to use the same unit. If they don't, D3 and D5 will jump when a tick arrives between chain polls. The tick tape shows the WS values next to the scored ones, so check this during the first live session.
- **Connection count.** The monitor uses 1 of Dhan's 5 WebSocket connections per account.
