# GUARDRAILS

**Read before every commit.** These are not style preferences. Violating one is a bug, not a disagreement.

Every rule here has an enforcement mechanism. A rule without enforcement is a comment, and comments do not survive contact with a deadline.

---

## 0. THE PRIME DIRECTIVE

> **A wrong number is worse than no number.**

An exception at 09:20 costs you one session. A fabricated value that looks plausible corrupts every downstream metric, silently, for months — and you will only discover it after you have made decisions based on it.

When in doubt: refuse, log the reason, and stop. Never fill a gap with something reasonable-looking.

---

## 1. STRUCTURAL INVARIANTS

Each has an enforcement mechanism. If you find yourself needing to weaken one, stop and ask.

### I1 — Strategies are pure

`Strategy.evaluate()` takes a snapshot and returns a decision. Nothing else.

**Forbidden inside `strategies/`:** `datetime.now()`, `time.time()`, `random`, `requests`, `httpx`, `open()`, any database call, any environment read.

**Enforcement:** custom lint rule `no-impurity-in-strategies`, runs in `make lint`, fails CI.

**Why:** same snapshot + same config = identical card, forever. This is what makes an audit possible and what makes backtest, paper and live provably the same system.

### I2 — One clock, injected

All wall-clock reads go through the injected `Clock`. `RealClock` is IST (`Asia/Kolkata`). `SimClock` is for replay.

**Enforcement:** lint bans `datetime.now`/`date.today`/`time.time` outside `core/clock.py`.

**Why:** a naive `datetime.now()` on a UTC host stamps a 10:15 IST scan as 04:45 and silently corrupts D7's noon switch, D8's ladder and 13:30 override, D10 theta, context phases, and the straddle/candle selector. Every one of those produces a plausible card. None of them is right.

### I3 — The forming bar does not exist

`BarBuilder` exposes closed bars only. There is no method, property, or debug accessor returning an unclosed bar.

**Enforcement:** the class has no such accessor; a test asserts the public API contains nothing matching `forming|current|partial|building`.

**Why:** a bar that hasn't closed is a number that doesn't exist yet. This is the single largest source of lookahead bias in every backtest ever written. The historical `[:-0]` slicing bug silently zeroed HV30 for every session — `closed()` returns `[]` when `len < 2` and the slice is explicit, so it cannot recur.

### I4 — `UNAVAILABLE` is not `0.0`

Canonical fields are `Optional`. `None` means the source cannot provide it.

**Forbidden:** `value or 0.0`, `value if value else 0`, `dict.get(k, 0.0)`, `float(value or 0)`.

**Allowed:** an explicit, named, tested guard — e.g. `prev_close <= 0 → ltp_change_pct = 0.0` — documented in the manual and covered by a test asserting that exact case.

**Enforcement:** lint rule flags the forbidden patterns. Each named guard is registered in `features/guards.py` with a docstring citing its source in the manual.

### I5 — Stops evaluate on 5m close, never tick

The stop evaluator subscribes to `BarClose(5m)` events. It has no tick subscription and no access to the tick stream.

**Enforcement:** structural. `StopEvaluator.__init__` accepts a `BarCloseStream`, not an event bus. Wiring it to ticks is a type error.

**Why:** stop-hunt guard. Also, this closes defect A2 permanently rather than fixing it once.

**Exception (operator, 2026-09-29) -- the tick ladder, PAPER ONLY.**
`execution/tick_ladder.py` checks the averaging ladder's target/stop on every
live feed tick, as a second simulated book beside the unchanged 5m ladder, so
the two exit timings can be compared on the same days (FINDINGS.md F-118). It
places no orders and never touches `OrderManager`, a broker, or
`StopEvaluator`. The exception is scoped to that one module: **the live stop
evaluator still sees only `BarClose(5m)`**, and moving any tick-driven exit
into the order path needs a fresh operator decision, not this one.

The monitor's paper books (outside the framework, never import it, no broker) also
exit on ticks: the ladder (F-120) and the pure-trailing book (F-122, operator
2026-10-19, paper only). Same scope: simulated fills only.

### I6 — Position state comes from fills

`Position` is reconstructed only from `Fill` records — broker truth. There is no code path that sets position quantity, average price, or state from a decision or signal price.

**Enforcement:** `Position` has no public mutators. It is built by `PositionManager.from_fills()`. A test asserts no other construction path exists.

### I7 — Locks block orders, never scanning

Kill switch, soft lock, hard flat, streak limits and cooldowns sit on the **order path only**. Scanning, scoring, logging and card persistence continue under every lock state.

**Enforcement:** the overlay is a gate inside `OrderManager.place()`. It is not called by the runner and cannot be bypassed by it. Test: with `state/KILL` present, a scan still produces and persists a full card.

**Why:** a locked session is still generating evidence. Losing that evidence is losing the only thing that eventually answers whether the edge is real.

### I8 — Config stamp is the cohort boundary

Every persisted row carries `config_stamp` (`sha256(resolved_config)[:8]`). Metrics are never pooled across stamps.

**Enforcement:** analytics helpers raise on cross-stamp grouping unless explicitly overridden with a named argument.

### I9 — Strategies cannot observe their mode

`Mode` is not passed to `evaluate()`. A strategy cannot know whether it is paper or live.

**Why:** it is the only way to guarantee behaviour is identical across modes.

### I10 — Every order carries a strategy tag

`OrderRequest.strategy_tag` has **no default**. An untagged order cannot be constructed.

**Why:** SEBI's framework requires unique algo/strategy identification on every order. Enforcement by construction, not by validation, because validation can be skipped.

---

## 2. HARD PROHIBITIONS

Things that must never appear in a commit.

| # | Never | Instead |
|---|---|---|
| 1 | `execution.armed: true` in any committed config | Arming is an operator action, never a code change |
| 2 | A default, env var, or CLI flag that bypasses the triple arming gate | Config + env + CLI, all three, always |
| 3 | Hardcoded lot size | Read from the scrip master at runtime. NIFTY's lot size changed in Jan 2026 and will change again |
| 4 | Hardcoded security IDs or expiry dates | Resolve from the scrip master |
| 5 | A blind resubmit after an order timeout | Poll status. **Never assume a sent order didn't fill** |
| 6 | Catching a broad `Exception` and continuing | Catch specific types. An unhandled error must halt orders, not be swallowed |
| 7 | `print()` in library code | `structlog` |
| 8 | Secrets, tokens, or account IDs in code, config, logs, or commit messages | Environment variables; redact in logs |
| 9 | Deleting or rewriting rows in `decisions`, `orders`, `fills`, or `audit` | Append-only. Corrections are new rows |
| 10 | Anti-traps that add score or promote a verdict | Anti-traps **only restrict**. Property-tested |
| 11 | Feeding `iv_broker` to a strategy | Compute IV via BSM. Broker IV is logged as a cross-check only |
| 12 | Retry loops without a bound and a backoff | Bounded, with jitter. A reject storm is a way to breach your OPS limit |

---

## 3. SAFETY DEFAULTS

Everything defaults to the safe state. If a config key is missing, the system must behave as though the answer were "no".

| Setting | Default | Rationale |
|---|---|---|
| `execution.armed` | `false` | Triple gate required |
| `execution.adverse_adds.enabled` | `false` | Defect A1 is unresolved; ruling deferred |
| `strategies.*.cleared_modes` | `{}` (empty) | A strategy runs in no mode until explicitly cleared |
| `live_eligible` on a card | `false` | Promoted only when every gate passes |
| Broker | `PaperBroker` | `DhanBroker` requires all three arming gates |
| OPS limit | 5/s | Ceiling is 10; run at half |
| Missing config key | **raise** | Never silently default a threshold |
| Unknown data field | `None` | Never `0.0` |

---

## 4. FINANCIAL SAFETY

| Rule | Detail |
|---|---|
| Per-trade risk | ≤ configured % of session capital, including planned adds |
| Daily locks | Soft lock is **sticky** — no release on recovery. Hard flat flattens and halts |
| Sizing | Resolved from capital at session start, stamped into the session record |
| EOD | Flatten 15:15, engine stop 15:30 — enforced by the scheduler, not by strategy logic |
| Kill file | `state/KILL` checked every loop iteration, not once at startup |
| Reconciliation | On startup and every 60s. Local state disagreeing with broker state halts orders and alerts |
| Slippage halt | Configured bps threshold halts new orders |
| Idempotency | Deterministic key per order. Duplicates refused at the manager, before the wire |

---

## 5. WHAT REQUIRES ASKING FIRST

Stop and ask before:

- Changing anything in `docs/GUARDRAILS.md` or the invariants
- Adding a dependency
- Changing a threshold, band edge, or formula that appears in a strategy's manual
- Changing the database schema (write a migration; never edit `schema.sql` in place)
- Anything touching the arming gate, the OPS limiter, or the audit log
- Deviating from `docs/PLAN.md`
- Resolving an ambiguity, silence, or self-contradiction in a strategy's manual

The last one matters most. **There is no prior implementation to fall back on.** A strategy's manual is its only specification, and where it does not say, nobody has decided yet. Filling that gap with a reasonable-looking choice is how an undocumented behaviour becomes permanent. Write it in `docs/FINDINGS.md` and ask.

This applies with particular force to items a manual itself flags as unconfirmed or reconstructed, and to the framework's own `[KD-CONFIRM]` risk defaults and the deferred adverse-add behaviour. Those are open design questions, not implementation details.

---

## 6. COMPLIANCE — NOT OPTIONAL

SEBI's retail algo framework has been fully in force since 1 April 2026.

| Requirement | Implementation |
|---|---|
| Static IP | Preflight asserts outbound IP matches the registered value; refuses to start otherwise |
| Algo/strategy ID | `strategy_tag`, required by construction (I10) |
| < 10 orders/second | Token bucket at 5 OPS, plus 250/min and 7,000/day counters. Last gate before the wire |
| 5-year audit retention | Hash-chained append-only `audit` table; each row includes the previous row's hash |
| Indian hosting | Mumbai VPS |

Breaking any of these is a regulatory issue, not a bug report.

---

## 7. THE REVIEW CHECKLIST

Before every commit:

- [ ] `make check` green
- [ ] No `None → 0.0` outside a named, registered guard
- [ ] No hardcoded lot size, security ID, or expiry
- [ ] No new dependency
- [ ] Nothing armed; nothing bypasses the triple gate
- [ ] No secrets in code, config, logs, or the commit message
- [ ] New behaviour has a test, including a failure case
- [ ] Anti-trap changes property-tested to only restrict
- [ ] Schema changes are migrations, not edits
- [ ] Acceptance criterion cited in the commit message
- [ ] Open questions written to `docs/FINDINGS.md`