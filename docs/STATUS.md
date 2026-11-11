# STATUS — read this first

**Last updated: 2026-09-27 (two operator-directed changes landed: the
side-divergence verdict override, F-114, and the averaging-ladder paper
experiment, F-115. Both are inside `strategy_params.iof`, so the config stamp
changed — results from before 2026-09-27 are a DIFFERENT COHORT and must not be
pooled with what follows, STRATEGY.md Part 5.)**

Prior: 2026-09-08 — IOF v2 ported and verified output-identical to the
reference build; F-110 wiring closed — locked baseline + per-leg 5m candles +
VIX now flow into `run_paper`.

This file is a *pointer*, not a second source of truth.
`PLAN.md` owns the plan · `FINDINGS.md` owns the findings ·
`make gate PHASE=n` owns what is actually done.

---

## 1. THE STANDING CONSTRAINT — read before touching anything

> **Do not alter a strategy's specified rules.** Every band edge, threshold,
> formula, tier rule, veto, target multiplier, stop rule and time switch in a
> strategy's manual is specified, not yours to change — however good the
> argument. **And the pricing model** is Black-Scholes, specified in
> `CLAUDE.md`, `ARCHITECTURE.md` §2 and §3.1, and `PLAN.md`.

**The trap this exists to prevent:** mistaking a *specified rule* for a
*silence*. A specified rule is not yours to change. A genuine silence cannot be
filled by you either — it goes to `FINDINGS.md` and waits (`GUARDRAILS.md` §5).
**Both end in "ask".** Before proposing any behavioural change, grep the
documents for the thing first.

---

## 2. Resume in four commands

```bash
make check                    # ruff + format + mypy + guardrail lint + all tests
python autologin.py check     # the Dhan token is 24h; it is probably dead
python -m algoframework.cli.preflight
make gate PHASE=0             # PHASE=0 / 1 / 2 / 4 / 5
```

**The two 2026-09-27 operator changes** (read F-114 / F-115 before touching
either — each names the boundaries that were decided rather than stated):

* **F-114, the spread rule.** `|adj_CE - adj_PE| >= 10` and chosen `adj > 15` promotes the chosen side
  to a live ENTER regardless of tier or decision band. Anti-traps still veto it;
  a hard-skipped leg is never rescued. `strategy_params.iof.spread_rule`.
* **F-116, the traded leg.** The ladder buys **one strike OTM** (CE above ATM,
  PE below); scoring still reads ATM. An unusable offset strike refuses the
  trade rather than falling back. The 4/10 bracket still trades ATM.
* **F-115, the averaging ladder.** A *second* paper experiment beside the Part
  3.2 4/10 bracket: +Rs3 / -Rs8 off the running average, averaging down 3 times,
  the 4th stop flat. Simulated — it places no orders.
  `strategy_params.iof.ladder`; `execution/paper_ladder.py`.

* **F-121, the dominance rule (2026-10-14).** chosen `adj > 12` and the
  other side's `adj < 2` is a live ENTER on the chosen side -- an additional
  trigger beside F-114. `strategy_params.iof.dominance_rule`; mirrored in the
  monitor's scorer. New cohort.

* **F-118, the tick ladder (2026-09-29).** A *third* paper book: the F-115
  ladder's exact rule, but target/stop checked on every live WebSocket tick
  instead of the 5m close. A scoped, paper-only exception to I5
  (`GUARDRAILS.md`). `execution/tick_ladder.py`; on whenever the ladder is;
  `--no-tick-ladder` disables it. Log: `<strategy>_tick_ladder_<day>.csv`.

* **F-120, paper trading in the monitor (2026-10-05).** The cron `run_paper`
  session is DISABLED. Paper trading now runs inside the Streamlit monitor
  (`monitoring_app/monitor/paper.py`, "Paper trading" screen): 5m scans
  09:30–15:25 (entries to 15:15, flat 15:25), +3 / −8 off the average, 3 averages, 4th stop flat, on ticks.
  Logs in `logs/streamlit/` (same names and columns as below).

* **F-123, the hard-skip dip rule (2026-10-23).** Both sides hard-skipped,
  `|adj_CE - adj_PE| >= 15`, higher adj > 0, no `d3_illiquid`, and no anti-trap or
  regime C: the scan arms a tick watch on that side's traded strike until the next scan.
  An LTP more than Rs5 below the LTP 5 minutes earlier BUYS it, in both paper books.
  `strategy_params.iof.hard_skip_dip_rule`; `monitoring_app/monitor/dip.py`. New cohort.

* **F-122, split monitor (2026-10-19).** The monitor runs as 3 processes (data
  service, ladder executor, UI) over a localhost hub; `restart.sh` starts split mode.
  The pure-trailing book F-122 added was **REMOVED 2026-11-09** (operator): the ladder
  is the only paper book. Old logs stay in `logs/streamlit/<day>/trail/`.

* **F-126, the hold book (2026-11-11).** A second paper book beside the unchanged
  ladder on the same ENTER scans: bought at the ask, sold at the bid, no averaging, stop
  bid <= entry−8, time exit 120 min, EOD. Net of charges per trade. Split mode is now
  4 processes (data, ladder, hold, UI). Logs: `logs/streamlit/<day>/hold/`. Research
  behind it: F-124 (new strategy study), F-125 (ladder diagnosis).

**Logs are in dated folders (2026-10-07):** `logs/<YYYYMMDD>/` for `run_paper`,
`logs/streamlit/<YYYYMMDD>/` for the monitor; the monitor also writes
`iof_trades_<day>.csv` (per-trade max upside / drawdown in rupees) and has an
"Analysis" screen for history and verification. Older flat files stay where they are.

Three logs now, all under `logs/` and all written per scan:
`<strategy>_signals_<day>.csv` (the chosen side),
`<strategy>_both_sides_<day>.csv` (CE and PE side by side, plus the spread), and
`<strategy>_ladder_<day>.csv` (the ladder's events and P&L).

**To actually run it** (paper, cannot place a real order):

```bash
python -m algoframework.cli.run_paper --eod-flat 15:15 --iterations 50 --interval 3
```

`--eod-flat` is required and has no default. See `docs/RUNBOOK.md` for start /
stop / arm / disarm / kill / recover / EOD.

`make gate PHASE=1` includes live probes against Dhan. **Outside 09:15–15:30 IST
they SKIP, and pytest counts a skip as a pass** — so run it during market hours
for the result to mean anything. `make test-fast` is the offline-only suite.

If the token is dead: regenerate at web.dhan.co → My Profile → Access DhanHQ
APIs, then `python autologin.py set` (hidden prompt; never paste it into a
command line or chat).

---

## 3. Where the build stands

| Phase | State |
|---|---|
| **0 — Foundations** | **COMPLETE.** Gate 15/15. |
| **1 — Data layer** | **COMPLETE.** Gate 19/19, verified against the live feed and a 25-minute drill. |
| **2 — Feature layer** | **BUILT.** 1 criterion blocked — the delta cross-check against Dhan's greeks is unachievable by construction (Dhan's greeks match no reproducible model). |
| **4 — Execution & risk** | **BUILT — gate 23/25.** The two open criteria are strategy policy, not framework code. |
| **5 — Runtime & deployment** | **BUILT — gate 13/17.** A live paper session runs end to end; the rest need the VPS. |
| 3 — Strategy plugin | **IOF v2 PORTED (2026-09-04) from the operator's working `iof_v2` build.** `strategies/iof/` is a faithful port of that build's `iof/*` engine; `strategy_params.iof` in `config/framework.yaml` is its `params.yaml` verbatim. The `expansion` reference card is reproduced in tests. It scores off Dhan's own IV/delta (`atm_broker_greeks`, F-112) — **no `pricing:` block needed**. `run_paper --scan-every MIN` gives it an N-minute heartbeat (F-113). **F-110 RESOLVED (2026-09-08):** `run_paper` now captures a locked `SessionBaselines` (persisted, day-keyed) and attaches the index + ATM-leg 5m candles and current VIX to every scanned snapshot, so D1/D9/D11/D12/regime run at full fidelity; `DhanRestSource.daily()` was added for the daily history hv30/y-H/L/C need. Also present: `sma_crossover`. |

**Phase order was 0 → 1 → 2 → 4 → 5.** The framework was built first: the
execution layer is blocked on nothing, so it was finished ahead of any strategy.

### What exists
```
core/        contracts clock config capability registry modes errors
data/        normalize barbuilder staleness throttle feed_process scripmaster
data/sources base dhan_rest dhan_ws dhan_ws_protocol dhan_auth replay(stub)
features/    pricing chain candles session indicators standard guards base
strategies/  base.py + example/ + supertrend_scalper/ + sma_crossover/ + iof/ (v2, params-gated)
persistence/ schema + migration runner        observability/ logging
tools/       lint phase_gate                   autologin.py (token lifecycle)
```

`strategies/example/` is a deliberately minimal strategy that exists to prove
the framework runs a plugin it knows nothing about. `strategies/supertrend_scalper/`
was built to an operator spec of 2026-08-31 and is independent of IOF.

### Built beyond `PLAN.md`'s task list
Each is flagged in FINDINGS.
`core/modes.py` + `core/errors.py` (F-060) · `cli/dump.py` pulled forward from
Phase 1 (F-069) · `features/guards.py` pulled forward from Phase 2 (F-063) ·
`tools/phase_gate.py` (F-076) · `autologin.py` (operator-requested).

---

## 4. NEXT — integrating the new strategy

The framework side of Phase 2 is built: `pricing.py` (BSM + Brent IV solve +
greeks), `chain.py` (pcr, max_pain, oi_concentration, atm_strike, straddle),
`candles.py` (closed, vol_velocity, hv30), `session.py` (baselines, locked +
persisted), `base.py` (FeatureEngine), and the §3.2/§3.3 data-hygiene guards.

**F-013 still gates *running* any BSM-priced strategy.** `pricing.py` needs five
values no document states:

| Needed | Note |
|---|---|
| risk-free rate `r` | |
| dividend yield `q` | |
| day-count convention | calendar/365 fits Dhan's own greeks best |
| the expiry **instant** | F-073: the scrip master stamps 14:30, not 15:30 |
| IV price basis | `ltp` or `mid` |

These are **silences, not rules** — they cannot be chosen in code. `PricingConfig`
(`core/config.py`) holds them with **no defaults**; the `pricing:` block in
`config/framework.yaml` is **commented out**, with every value explained. While
absent, `require_pricing()` refuses with a message naming F-013. Values are
hashed into the config stamp, so setting them starts a new cohort.

**To unblock: uncomment that block and fill it in** once the new strategy's spec
states (or the operator rules on) each value.

Analysis already done — **do not redo it**, it is in FINDINGS: put-call parity
gives a model-free forward consistent to 0.64 points across 8 strikes; Dhan's
published greeks match no single convention and are a *cross-check, not a target*.

---

## 5. Operational — two things need doing

1. **Rotation is still on cron and is NOT wake-safe.** It failed in the field
   (F-096): three runs missed while the laptop slept, token died. macOS cron
   does not run jobs missed during sleep and does not report skipping them.
   ```bash
   python autologin.py install-launchd --write
   launchctl load ~/Library/LaunchAgents/com.algoframework.autologin.plist
   crontab -e     # delete the two autologin lines so both do not rotate
   ```
2. **Nothing is committed.** `git init` was run; **0 commits**, all paths
   untracked. `CLAUDE.md` ground rule 5 wants small, independently-green
   commits each citing an acceptance criterion. Not done because `CLAUDE.md`
   says commit only when asked.

---

## 6. Method — how work is done here

Non-negotiable, and every one has been paid for at least once:

* **Never write a parser from documentation.** Pull the real payload
  (`python -m algoframework.cli.dump ...`), read it, save it as a fixture with
  a `PROVENANCE.md`. Four bugs came from not doing this — F-074, F-082
  (destroyed a live token), F-091, F-092.
* **Size and shape checks validate framing, not meaning.** A field mistyped
  `int32` for `float32` passes every length assertion (F-091).
* **Verify timestamps against the wall clock**, not just that they parse. Dhan
  uses two different epoch conventions across two endpoints (F-092).
* **Anything uncertain goes to `FINDINGS.md` and waits.** Do not guess.
* `make check` must be green before saying a task is done.
