# CLAUDE.md

Instructions for Claude Code working in this repository. Read this fully before your first edit. Re-read `docs/GUARDRAILS.md` before every commit.

---

## What this is

A modular, multi-strategy algorithmic trading framework for Indian index options, running on DhanHQ v2.

**v1 scope: paper trading + live trading. NIFTY only. The first strategy plugin arrives separately.**

Money moves through this code. A bug here is not a failed test — it is a real loss in a real account, and in some cases a regulatory breach. Behave accordingly.

---

## The documents

Read in this order. Do not start work having read only this file.

| Document | Contents | When to read |
|---|---|---|
| `docs/GUARDRAILS.md` | Invariants, forbidden patterns, safety rules | **Before every commit.** Non-negotiable. |
| `docs/ARCHITECTURE.md` | Module tree, contracts, data flow, interface signatures | Before writing any module |
| `docs/PLAN.md` | Phases, tasks, acceptance criteria | Before starting a phase |
| `docs/WORKFLOW.md` | How to build here — process, debugging, commits | Before your first task |
| `docs/WRITING_A_STRATEGY.md` | The strategy contract, end to end | Before writing a strategy |

**There is no prior implementation.** Everything is built from scratch. A strategy is specified by its own manual, supplied separately; where that spec is ambiguous, silent, or self-contradictory, that is a question for the operator — write it in `docs/FINDINGS.md` and ask. Do not invent a behaviour and proceed.

---

## Ground rules

1. **Phase gates are real.** Do not start phase N+1 until every acceptance criterion in phase N passes in CI. If you think a criterion is wrong, say so and stop — do not route around it.

2. **Never invent a number.** If data is missing, the value is `None` and it propagates to a refusal. `None → 0.0` anywhere outside a named, tested guard is a bug. A fabricated figure corrupts the validation set permanently and is worse than a crash.

3. **Never arm execution.** `execution.armed` stays `false` in every commit. The triple arming gate (config + env + CLI) is the operator's decision, never yours. Do not write code that defaults to armed, and do not add convenience flags that bypass the gate.

4. **Ask before deviating.** If a task seems wrong, underspecified, or contradicts another document, stop and ask. Do not improvise around ambiguity in a trading system.

5. **Small commits, each independently green.** One logical change. Tests pass at every commit, not just at the end of a branch.

6. **No new dependencies without asking.** Every dependency is attack surface and a future breakage. The approved set is in `pyproject.toml`.

7. **Don't optimize anything until it's measured.** The live path is network-bound (~25–80 ms tick-to-order, of which compute is under 1 ms). Plain Python is 100× faster than this system needs. No Cython, no Numba, no micro-optimization without a profile showing a real bottleneck. See `docs/WORKFLOW.md`.

---

## Commands

```bash
make setup           # venv + deps + pre-commit hooks
make test            # full suite
make test-fast       # unit only, no integration
make lint            # ruff + mypy + custom guardrail rules
make check           # lint + test — run before every commit
make preflight       # four-layer preflight against live config
make paper           # paper session (never places real orders)
```

`make check` must be green before you say a task is done. "Done" means green, not "written".

---

## Repository layout

```
algoframework/
  core/          contracts · clock · config · capability · registry
  data/          scripmaster · sources (dhan_ws, dhan_rest, replay) · barbuilder
  features/      pricing (BSM) · chain · candles · session baselines
  strategies/    base + strategy plugins
  risk/          capital · limits · overlay · sizing
  execution/     broker (paper, dhan, backtest-stub) · order_manager · position_manager
  runtime/       session · scheduler · heartbeat
  persistence/   schema · migrations · decision_log · audit
  observability/ logging · metrics · alerts
  cli/           preflight · scan · run_paper · run_live · selftest
tests/
  unit/ integration/ adversarial/
docs/
```

Full detail in `docs/ARCHITECTURE.md`. Do not create top-level directories without asking.

---

## The five invariants you will be tempted to break

Summarized here because they are the ones that break under deadline pressure. Full list in `docs/GUARDRAILS.md`.

1. **Strategies are pure.** No I/O, no clock, no randomness, no network inside `strategies/`. Enforced by lint.
2. **The forming bar does not exist.** `BarBuilder` has no accessor returning an unclosed bar. Do not add one "just for debugging".
3. **Stops evaluate on 5m close, never tick.** The stop evaluator subscribes to `BarClose(5m)` only. Do not give it a tick subscription.
4. **Position state comes from fills, never from decisions.** There is no code path that sets position from a signal price.
5. **Locks block orders, never scanning.** Scanning and logging continue under every lock state.

---

## Definition of done

A task is done when all of these are true:

- [ ] `make check` green
- [ ] New behaviour covered by tests, including at least one failure case
- [ ] No `None → 0.0` coercion outside a named guard
- [ ] No hardcoded lot size, security ID, or expiry
- [ ] Structured logs emitted for anything an operator would need at 09:20 on a bad morning
- [ ] Acceptance criterion from `docs/PLAN.md` explicitly referenced in the commit message
- [ ] Anything you were unsure about is written down in `docs/FINDINGS.md`

---

## Resuming work

**Read `docs/STATUS.md` first.** It records where the build stands, what blocks
the next phase, and the standing constraints. It is a pointer, not a second
source of truth — `PLAN.md` owns the plan, `FINDINGS.md` owns the open
questions, `make gate PHASE=n` owns what is actually done.

---

## When you are stuck or uncertain

Write it down in `docs/FINDINGS.md` and ask. Do not guess and proceed.

Uncertainty is signal. In a trading system, a documented open question is a cheap asset and a silent assumption is an expensive liability.