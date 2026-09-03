# STATUS — read this first

**Last updated: 2026-09-03 (framework complete; IOF removed; awaiting a new strategy spec).**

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
| 3 — Strategy plugin | **AWAITING SPEC.** The IOF strategy and its manual, spec corpus, and parity harness were removed on 2026-09-03 by operator instruction. A new strategy spec will be supplied. |

**Phase order was 0 → 1 → 2 → 4 → 5.** The framework was built first: the
execution layer is blocked on nothing, so it was finished ahead of any strategy.

### What exists
```
core/        contracts clock config capability registry modes errors
data/        normalize barbuilder staleness throttle feed_process scripmaster
data/sources base dhan_rest dhan_ws dhan_ws_protocol dhan_auth replay(stub)
features/    pricing chain candles session indicators standard guards base
strategies/  base.py + example/ (a minimal non-trading demo) + supertrend_scalper/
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
