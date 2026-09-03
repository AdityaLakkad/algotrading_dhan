# PLAN

Phases 0–5 to a live-capable v1. Then a 4–8 week paper soak before any capital.

> **Phase 3 (the strategy plugin) is not specified here.** The original Phase 3
> strategy (IOF) and its manual were removed on 2026-09-03 by operator
> instruction. A new strategy spec will be supplied and slotted in as an
> importable plugin against the framework contract in `docs/WRITING_A_STRATEGY.md`.

**Phase gates are real.** Do not start phase N+1 until every acceptance criterion in phase N passes in CI. If a criterion looks wrong, stop and say so — do not route around it.

Cite the acceptance criterion in every commit message.

---

## SCOPE

| | |
|---|---|
| **v1 delivers** | Paper + live trading. NIFTY only. First strategy plugin supplied separately |
| **Deferred to v2** | Backtest engine, CSV→Parquet ETL, portfolio-level risk, adverse adds |
| **Built anyway** | Clock injection, `ReplayAdapter` + `BacktestBroker` stubs, capability contracts, research-grade decision + snapshot logging |
| **Capital** | ₹1–3L, scaling → all risk constants are **% of session capital** |
| **IV/Greeks** | BSM in-framework, identical in every mode. Broker IV logged as cross-check only |

---

## PHASE 0 — Foundations · Weeks 1–2

**Build:** repo skeleton, `core/` in full, config loader with Pydantic + sha256 stamping, `Clock` + lint enforcement, persistence schema + migrations, structlog, CI, scrip-master loader.

**Tasks**
1. Repo, `pyproject.toml`, `Makefile`, pre-commit, CI pipeline
2. `core/contracts.py` — every frozen dataclass in `ARCHITECTURE.md` §3
3. `core/clock.py` — `Clock` protocol, `RealClock` (IST), `SimClock`
4. Custom lint rules: `no-impurity-in-strategies`, `no-naive-datetime`, `no-none-coercion`
5. `core/config.py` — Pydantic models, loader, `sha256(resolved)[:8]` stamp
6. `core/capability.py` — `Availability`, `SourceCapabilities`, `FeatureRequirements`, `check()`
7. `core/registry.py` — plugin discovery
8. `persistence/schema.sql` + migration runner
9. `observability/logging.py` — structlog → JSON lines, secret redaction
10. `data/scripmaster.py` — instrument resolution, **lot size at runtime**

**Acceptance**
- [ ] `make check` green; CI runs on every push
- [ ] Lint provably fails a commit containing `datetime.now()` inside `strategies/`
- [ ] Lint provably fails a commit containing `value or 0.0` on an Optional field
- [ ] Same `params.yaml` → same stamp across processes and machines; one changed byte → different stamp
- [ ] Migration runner: empty DB → current schema; old DB → current, no data loss **(closes A4)**
- [ ] Scrip master resolves NIFTY security ID and lot size at runtime
- [ ] Test asserts **no lot size is hardcoded anywhere in the tree**
- [ ] `SimClock` and `RealClock` interchangeable in a smoke test
- [ ] Secrets redacted in log output (test with a fake token)

---

## PHASE 1 — Data layer · Weeks 3–4

**Build:** Dhan WS adapter, chain REST poller, normalization, `BarBuilder`, staleness gate, capability declarations, replay stub.

> **Start by dumping real payloads and reading them.** `scan/live.py` field mappings in the previous implementation were never run against a live chain. Validate every mapping against a real response in week 3, not week 12. See `WORKFLOW.md` §1.

**Tasks**
1. `cli/dump.py` — pull and save raw payloads as versioned fixtures
2. `data/sources/dhan_ws.py` — binary decode, subscribe, reconnect with backoff, **gap logging**
3. `data/sources/dhan_rest.py` — chain poller with 3s throttle, quotes, historical
4. `data/normalize.py` — payload → canonical, every mapping fixture-tested
5. `data/barbuilder.py` — 1s/1m/5m, forming bar inaccessible
6. `data/staleness.py` — 300s gate, checked **after** the pull
7. `SourceCapabilities` for each source, honestly declared
8. `data/sources/replay.py` — interface stub, raises `NotImplementedError`
9. Feed decode in its own process; queue handoff; nothing blocks the socket

**Acceptance**
- [ ] 30-minute live session: zero decode errors, zero unhandled exceptions
- [ ] Deliberate socket kill → reconnect within 5s, resubscribe verified, **gap recorded in the log**
- [ ] `BarBuilder` public API contains nothing matching `forming|current|partial|building`
- [ ] 5m bars built from ticks match Dhan's historical 5m bars for the same session within tick-rounding tolerance
- [ ] Chain poller never exceeds 1 request / 3s under load (fake-clock rate-limit test)
- [ ] Staleness gate rejects a >300s snapshot, checked after the pull
- [ ] Every field mapping has a fixture test against a **real saved payload**
- [ ] `capabilities()` reports `UNAVAILABLE` accurately for fields the source lacks

---

## PHASE 2 — Feature layer · Weeks 5–6

**Build:** `FeatureEngine`, BSM pricing, chain features, candle features, session baselines.

**Tasks**
1. `features/base.py` — declarative specs, incremental state
2. `features/guards.py` — every named `None →` guard, registered with a documented citation
3. `features/pricing.py` — IV solve (Brent), delta/gamma/vega/theta
4. `features/chain.py` — `pcr`, `max_pain`, `oi_concentration`, OI guards
5. `features/candles.py` — `closed()`, `body_ratio`, `vol_velocity`
6. `features/session.py` — baselines with disk persistence
7. IV cross-check: log `iv_broker` alongside computed IV, alert on divergence

**OI guards — the data-hygiene rules for `oi_change_pct`**

| Case | Rule |
|---|---|
| Thin base, small ΔOI | `oi_prev < 100,000` ∧ `\|ΔOI\| < 10,000` → `0.0` |
| Thin base, real ΔOI | capped ±100% |
| Zero base, tiny OI | needs `oi ≥ 10,000`, else `0.0` |
| Zero base, real OI | → `+100%` |

Without these, a strike going 0 → 5 lots of OI reads as full-strength buildup into D2.

**Acceptance**
- [ ] BSM round-trip: price → IV → price recovers input to < 0.01
- [ ] Computed delta agrees with Dhan's published chain delta within 0.02 across a live chain (sanity, not authority)
- [ ] `pcr` guards: CE ≤ 0 → 1.0 if PE ≤ 0 else 9.99
- [ ] `vol_velocity` → 0.0 with < 6 closed bars; **240,000/100,000 = 2.40**
- [ ] `closed()` → `[]` when `len < 2`; 7 bars → 6 closed
- [ ] Explicit test that the `[:-0]` slicing bug cannot recur
- [ ] All four OI guard cases produce the table's outputs exactly
- [ ] `spread_pct` → 999.0 and `ask_bid_ratio` → 999.0 on invalid books
- [ ] Session baselines survive a process restart
- [ ] `base_late` flag set when baseline captured after 09:30

---

## PHASE ORDER — framework first

**Phases 4 and 5 — the framework — were built before any strategy.** A strategy
then arrives as a separate, importable plugin.

Order was: 0 → 1 → 2 → **4 → 5** → 3.

**Why this works rather than merely being allowed.** Phases 4 and 5 are blocked
on nothing a strategy owns: an order state machine, an idempotency key, an OPS
limiter and a reconciliation loop do not care which signal produced the card.
`ARCHITECTURE.md` §1 was built for exactly this — "the strategy layer is
identical in all three [modes]… everything else in this document exists to
protect that property" — so a framework with no strategy in it is the
architecture's intended shape, not a workaround.

**Strategy-specific risk numbers stay OUT of the framework.** A trail giveback
ladder, a per-trade rupee cap, a streak rule — these are strategy parameters,
not framework mechanics. The framework supplies the *mechanism* — a trail that
takes a giveback function, an overlay that takes thresholds — and the strategy
plus config supply the numbers.

---

## PHASE 3 — Strategy plugin  *(AWAITING SPEC)*

**The critical path. Do not compress.**

The strategy is specified by its own manual, supplied separately. It is built as
an importable plugin under `algoframework/strategies/<name>/`, against the
contract in `docs/WRITING_A_STRATEGY.md`, and is pure: no I/O, no clock, no
randomness, no network (enforced by lint).

**Verification method.** With no second implementation to differential-test
against, rely on: (1) a spec corpus — every table, worked example and verified
case from the strategy's manual as `(inputs.json, expected.json)`, reproduced
exactly; (2) property tests — invariants that hold for any valid input
(determinism, monotone trail, ordered targets, discounts only reduce); (3)
boundary fuzzing on every threshold in the spec; (4) where the scoring core is
table-heavy, a naive reference implementation fuzz-compared against production.

**The strategy's manual is the only spec.** Where it is silent or
self-contradictory, stop and ask — do not choose. See `GUARDRAILS.md` §5. Every
ambiguity found while transcribing goes straight to `FINDINGS.md`.

**Acceptance** — to be filled in from the new strategy's spec. At minimum:
- [ ] Every spec corpus case passes
- [ ] Reference and production scoring agree exactly under fuzzing
- [ ] Property tests hold: determinism, anti-traps only restrict, targets ordered, discounts only reduce
- [ ] Determinism: same snapshot + config → identical card across 1,000 runs
- [ ] Net-cost floor uses **runtime lot size**, never a hardcoded constant

---

## PHASE 4 — Execution & risk · Weeks 10–11

**Build:** order state machine, idempotency, position manager, trail, booking ladder, risk overlay, OPS limiter, reconciliation, `PaperBroker`, `DhanBroker`.

**Risk model — rupees to percentages.** Naive conversion at ₹2L preserves current behaviour:

| Control | Current | % at ₹2L | Status |
|---|---|---|---|
| Per-trade worst case | ₹5,000 | 2.5% | |
| Soft daily lock | −₹10,000 | 5.0% | sticky, no release on recovery |
| Hard flat | −₹25,000 | 12.5% | **`[KD-CONFIRM]` — severe at this capital** |
| Profit circuit | +₹60,000 | 30% | **`[KD-CONFIRM]` — unreachable, needs recalibration** |
| Confirm-add threshold | ₹750 | 0.375% | |
| Net-cost floor | ₹750 | **keep absolute** | it's a cost, not a risk |

Capital resolves **once at session start** and is stamped into the session record. Arming is blocked while any `[KD-CONFIRM]` is unresolved.

**Acceptance**
- [ ] State machine: SUBMITTED / OPEN / FILLED / PARTIAL / REJECTED / CANCELLED / FAILED, transitions tested
- [ ] Duplicate idempotency key → refused, nothing on the wire
- [ ] Ack timeout → **status poll, never blind resubmit** (explicit test)
- [ ] Bounded chase: 3 steps, 0.3% band, then stop
- [ ] Trail monotonic, stored as a **price** pinned to `ref_qty`: a peak raises the trail, booking a partial does not move it, a sag does not move it, a new higher peak raises it again. The giveback function is strategy-supplied, not hardcoded.
- [ ] `effective SL = max(structural, trail)`, 5m-close evaluated
- [ ] Booking ladder is strategy-supplied (levels + partial fractions + stop moves); framework applies it and never lets booking move the stop; EOD flatten time is a required session parameter
- [ ] `StopEvaluator` has no tick subscription — wiring one is a type error **(closes A2)**
- [ ] Locks block orders while scanning and logging continue **(I7)**
- [ ] Streak: 2 losses → size × 0.5; 3 losses → flat
- [ ] Cooldown 15 min; re-entry only if adj re-fires **higher**, once per signal/side
- [ ] `state/KILL` halts orders **mid-loop**, checked every iteration
- [ ] OPS limiter caps at 5/s, 250/min, 7000/day under a burst test
- [ ] Untagged order → construction raises. No default `strategy_tag` exists
- [ ] Overlay unreachable around: `OrderManager.place()` is the only path **(closes A5)**
- [ ] Reconciliation: kill mid-position, restart → position rebuilt from **broker fills**
- [ ] Triple arming gate: config + env + CLI. Any two → paper
- [ ] Audit log hash-chained; a tampered row is detectable
- [ ] Adverse adds default **off**; all three behaviours implemented and switchable **(deferred by decision, not decided)**

---

## PHASE 5 — Runtime, observability, deployment · Weeks 12–13

**Build:** session orchestrator, scheduler, preflight, heartbeat, alerting, metrics, systemd, runbook, drills.

**Preflight — four layers, all must pass:** token validity · scrip master + lot size · feed connectivity + staleness · DB migration state + config stamp match.

> **Layer 1 is stricter than "is the token valid".** Dhan SELF tokens last 24h and
> inherit the wall-clock time they were minted at, so a token generated at 11:27
> expires at 11:27 — two hours into every session. It passes every liveness check
> at 09:00 and then dies with a position open. Preflight must assert the token
> outlives *today's session* (15:30 IST + margin), not merely that it is
> unexpired. Built in Phase 0/1 as `assert_token_survives_session()`; Phase 5
> wires it into preflight. See `docs/FINDINGS.md` F-077.

**Failure drills — executed, not documented**

| Drill | Expected |
|---|---|
| Kill the feed mid-session | Alert within 60s; no orders on stale data |
| Expire the token mid-session | Detected, alerted, orders halted, scanning continues |
| Skip the 08:40 rotation, then start a session | Preflight refuses; `autologin.py ensure` recovers it |
| Broker returns 500 on place | Status poll, no duplicate |
| Broker rejects with margin error | Logged, position untouched, no retry storm |
| Kill the process holding a position | Restart reconciles from broker truth |
| Host clock set to UTC | Preflight refuses to start |
| Disk full | Graceful halt, not silent log loss |

**Acceptance**
- [ ] Full paper session 09:15–15:30, unattended, zero manual intervention
- [ ] Heartbeat alert within 60s of feed loss
- [ ] All seven drills executed, outcomes recorded in `docs/DRILLS.md`
- [ ] Latency histograms: tick→decision, decision→order, order→ack
- [ ] Static IP verified against Dhan; a request from another IP is rejected
- [ ] Runbook covers start, stop, arm, disarm, kill, recover, EOD, **and token rotation**
- [ ] Preflight refuses a token that expires before 15:30 IST + margin (**not** merely an expired one)
- [ ] `autologin.py ensure` runs unattended at 08:40 IST on weekdays and is monitored — a failed rotation alerts, it does not fail silently
- [ ] EOD outcome walk produces dual basis (`r_touch` / `r_close`) with `ambiguous` labelling where a target is touched and SL closed through in the same candle

---

## AFTER v1

| Weeks | Activity |
|---|---|
| 14–21 | **Paper soak.** Disarmed. Minimum 4 weeks, ideally 8 |
| 22+ | Arm at minimum size, contingent on Gate-1 progress |

**Gate-1:** ≥ 50 closed trades on ONE stamp, expectancy primary, `r_close` basis. Current status: **0 closed trades**. The break-even win rate depends on the strategy's booking ladder and will be computed from its spec.

Do not scale capital before Gate-1 clears. The framework is infrastructure for finding out whether the edge exists — it is not itself evidence that it does.

---

## OPEN ITEMS BLOCKING PROGRESS

| # | Item | Blocks |
|---|---|---|
| 1 | Hard-flat and profit-circuit percentages | Phase 4 arming |
| 2 | Adverse-add behaviour ruling | Nothing — flag defaults off |
| 3 | FY27 holiday calendar (`session.holidays` is empty; the market-gate holiday branch is inert) | Phase 5 |
| 4 | Dhan self-use algo registration | Phase 4 arming |
| 5 | Static IP registered with Dhan | Phase 1 live testing |
| 6 | BSM inputs `r`, `q`, day-count, expiry instant, IV basis (F-013) | Running any BSM-priced strategy |
| 7 | Dhan market-data plan expiry (2026-09-17) — renews separately from the access token | Phase 1 live feed |

---

## DEFERRED BY DECISION

Not blocked, not forgotten. Each has an explicit **revisit trigger** so it comes
back on evidence rather than on someone remembering.

| # | Item | Why deferred | Revisit when |
|---|---|---|---|
| D1 | **TOTP cold login** (`DHAN_PIN` + `DHAN_TOTP_SECRET` in `.dhan_env`, enabling `autologin.py login`) | Operator ruling 2026-08-27. Enabling it means the credentials file *is* the account permanently, rather than a self-expiring 24h lease, and it collapses two factors into one file. The cost buys recovery from a missed rotation — a failure that has not yet happened once. | **Two missed 08:40 rotations during the paper soak**, or moving to the Mumbai VPS where the secret can live in a keychain rather than a dotfile. Code path is built and inert (`can_cold_login` is False without both keys); enabling it is adding two lines to `.dhan_env`. See `FINDINGS.md` F-079. |

### D1 — what to do when it is revisited

1. Enable TOTP at web.dhan.co and record the base32 secret shown at setup.
2. Add `DHAN_PIN` and `DHAN_TOTP_SECRET` to `.dhan_env` (mode 600, already gitignored).
3. `python autologin.py check` — `cold login (TOTP)` flips to `configured`.
4. `python autologin.py login` — proves the cold path end to end.
5. Add a drill to Phase 5: **delete the token, run `ensure`, confirm unattended recovery.**

Do not skip step 4. The renewal path shipped untested against the live API and
cost a live token on first contact (`FINDINGS.md` F-082); the cold path consumes
credentials the same way and deserves the same proof.

### D1 trigger status — FIRED, but for a cause TOTP does not fix (2026-08-31)

Three rotations were missed (28 Aug ×2, 31 Aug) and the token died. That meets
the stated trigger. **It is not, however, evidence for TOTP.** The cause was
macOS `cron` silently skipping jobs missed while the laptop slept — TOTP cold
login runs from the same scheduler and would have been skipped identically.
See `FINDINGS.md` F-096; the fix applied was `launchd`, which runs missed jobs
on wake.

D1 therefore remains **deferred**. The trigger is revised: revisit TOTP if a
rotation is missed again *after* the scheduler is wake-safe, or on the move to
the Mumbai VPS.