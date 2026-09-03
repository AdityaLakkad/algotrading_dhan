# WORKFLOW — how to build in this repository

Guardrails tell you what not to do. This tells you how to work.

The through-line: **you do not understand a system you have not watched run on real data.** Most bugs in trading systems are not logic errors. They are somebody's confident assumption about what a field contains, written without ever looking.

---

## 1. BECOME ONE WITH THE DATA

Before writing a parser, a feature, or a normalizer: **pull the real payload and stare at it.**

```bash
python -m algoframework.cli.dump --source dhan_chain --underlying NIFTY --raw > /tmp/chain.json
```

Then actually read it. Field names, types, nulls, units, timestamp format and timezone, what a thin strike looks like at 09:16 versus 14:50, what happens to `oi_prev` on the first day of a new expiry.

An earlier options-trading build shipped `scan/live.py` field mappings that were **never run against a live chain response**. Do not inherit that. Every field mapping in this repo gets validated against a real payload, in Phase 1, week 3 — not discovered in week 12.

**Rules:**
- Never write a schema from documentation alone. Documentation lies by omission.
- Save real payloads as fixtures. Version them. They are the closest thing to a regression suite you will get.
- When a field is `null` in real data but "required" in the docs, the data wins.
- Print the actual value at least once before you trust the type annotation.

---

## 2. SHORTEST PATH TO END-TO-END

Get a thin vertical slice working before you make any layer good.

Phase 1's target is not "a complete data layer". It is: **one instrument, one field, from socket to a printed line, running against live NIFTY.** Once bytes flow end to end, every subsequent problem is a local one. Before that, every problem could be anywhere.

Same in Phase 3. Do not implement D1 through D12 and then run it. Implement D1, wire it into a card, print the card, verify it against the manual's worked example. Then D2.

**Corollary:** if you have been coding for two hours without executing anything, you are not building, you are speculating.

---

## 3. VERIFY AGAINST A KNOWN ANSWER, IMMEDIATELY

A good strategy spec ships a worked example with nearly every formula. Use them
as the first test, before writing the implementation. For the framework features
that already exist, the worked examples are:

```
vol_velocity      240,000 / 100,000 → 2.40
spread_pct        1.0 / 110.5 → 0.90%
ask_bid_ratio     1800 / 1500 → 1.20
oi_change_pct     (1,200,000 − 1,140,000) / 1,140,000 → +5.26%
```

Write the assertion first. Then make it pass. A function that has never produced a known-correct output on a known input is not implemented, it is drafted.

---

## 4. BAND EDGES ARE WHERE BUGS LIVE

This strategy is built almost entirely from threshold comparisons. Every one has two sides, and the interesting value is the one exactly on the line.

For every threshold, test **both sides and the boundary**:

```
+5.00 → 4        +5.01 → 5
11:59 → STRADDLE  12:00 → FLOOR
entry 199 → STRADDLE  entry 201 → FLOOR
gain 29% → STRADDLE   gain 31% → FLOOR
```

`>` versus `>=` is not a detail here. It is the difference between a T1 card and a T2 card, which is the difference between an order and a skip.

Use `hypothesis` to generate values clustered around every boundary. Do not rely on hand-picked examples alone.

---

## 5. DON'T ABSTRACT UNTIL THE THIRD INSTANCE

The framework is designed to be strategy-agnostic. That does not mean generalizing on day one.

Write the first strategy concretely. When a second strategy arrives and needs the same thing, duplicate it. On the third, extract.

Premature abstraction in this codebase has a specific failure mode: you build the generic version of something you have exactly one instance of, and it turns out to be shaped like that one strategy with extra indirection. Then the second strategy doesn't fit, and you have both an abstraction and a workaround.

**Exception — the seams in `docs/ARCHITECTURE.md` §7.** `Clock`, `Broker`, `DataSource` and the capability contract are built upfront because retrofitting them means a rewrite. Those are deliberate, listed, and finite. Nothing else gets speculative generality.

---

## 6. DON'T OPTIMIZE ANYTHING YOU HAVEN'T MEASURED

Measured reality for this system:

| Segment | Cost |
|---|---|
| Network + broker round trip | 25–80 ms |
| Everything you write in Python | < 1 ms |

Your compute is roughly 1% of your latency. Optimizing business logic from 0.2 ms to 0.02 ms improves tick-to-order by 0.2%.

**No Cython. No Numba. No micro-optimization.** Not until a profile shows a real bottleneck, and then only on the function the profiler names.

Where speed actually comes from, in order:
1. Mumbai VPS instead of home broadband — worth 30–50 ms
2. Incremental feature state instead of recomputing — a genuine 10–100×, and it's a design decision, not an optimization
3. Never blocking the feed thread — one slow DB write on the hot path costs more than every micro-optimization combined
4. Pre-warming instrument maps, lot sizes and baselines before 09:15
5. A persistent HTTP connection pool — re-establishing TLS per order costs more than your entire compute budget

If you find yourself writing clever code for speed, you are solving the wrong problem. Write the obvious thing. The obvious thing is fast enough by two orders of magnitude.

---

## 7. MAKE FAILURE LOUD

Silent success is the enemy. In a trading system, the dangerous state is not "crashed" — it is "running, producing plausible output, quietly wrong".

- Assert preconditions at module boundaries
- Log every refusal with a **reason code**, not a generic message
- If something is unexpected but non-fatal, it still gets logged at WARN with enough context to reconstruct it
- Never `except Exception: pass`. Never `except Exception: continue`
- A missing field is `None` and propagates to a refusal — never a default

**Test the failure paths, not just the happy path.** For every feature, write at least one test that makes it refuse, and assert on the reason code.

---

## 8. TRY TO BREAK IT — ADVERSARIALLY

Lookahead bugs pass every conventional test suite. The only defence is a suite that attacks.

`tests/adversarial/` must contain tests that deliberately attempt to:
- feed a forming bar into a feature
- feed a snapshot whose `ts` is ahead of the clock
- set the host clock to UTC and run preflight
- supply negative prices, zero OI, missing legs, an empty chain
- deliver ticks out of order
- reconnect the feed and lose 40 seconds silently

Each must fail **loudly**. A test that passes because the system produced a plausible card is a failed test.

---

## 9. COMMITS

One logical change. Green at every commit, not just at branch tips.

```
phase-2: implement max_pain with empty-chain guard

Verified against manual §3.3 worked example (24350).
Empty chain → 0.0. oi_concentration falls back to 1.0 with
< 2 live neighbours.

Acceptance: PLAN.md Phase 2 — "max_pain matches worked example"
```

Cite the acceptance criterion. It makes phase-gate review mechanical instead of archaeological.

If a commit message needs the word "and" twice, it is two commits.

---

## 10. WHEN YOU HIT SOMETHING UNCERTAIN

Write it in `docs/FINDINGS.md` and ask. Do not guess.

```markdown
## F-012 — oi_prev on expiry rollover day
**Phase:** 1
**Question:** On the first session of a new weekly expiry, Dhan returns
oi_prev = 0 for every strike rather than null.
Does the "zero base, real OI → +100%" guard fire for the whole chain?
**Impact:** D2 would read maximum buildup on every strike, one day a week.
**Blocked:** no — using None until ruled
```

Findings are cheap and permanent. Silent assumptions are expensive and invisible. In a system where the whole point is that a fabricated number corrupts the validation set forever, a written open question is one of the more valuable artifacts you can produce.

---

## 11. THE LOOP

For every task:

1. **Read** the acceptance criterion in `docs/PLAN.md`
2. **Look** at real data if the task touches external input
3. **Write the test first** — ideally from a worked example in the manual
4. **Write the dumbest implementation** that passes
5. **Run it** end to end, on real data if possible
6. **Add the failure cases** and the band edges
7. **`make check`**
8. **Commit**, citing the criterion
9. **Write down** anything you were unsure about

Steps 2 and 5 are the ones that get skipped under pressure. They are the ones that matter.
