# IOF v2 — Strategy Explained (plain English)

This document explains **what the strategy is trying to do**, **what data it needs**,
**how it turns that data into a signal**, and **how a trade is managed** — in
layman's terms. It is a companion to `CLAUDE.md` (which is for engineers).

Each section names the real variables / functions in a small code box so you can
jump into the source, but the explanation is the main thing. All numbers quoted
here live in `iof/config/params.yaml`.

---

## The one-line idea

> Intraday, **buy an at-the-money index option** (a call *or* a put) **only when
> option-market volatility is expanding and a real directional move is
> confirmed**. Stay out when volatility is collapsing or the market is dead.
> Every scan is logged; a trade is taken only when a strict checklist passes.

It trades the Indian index options — NIFTY, BANKNIFTY, FINNIFTY, SENSEX, BANKEX
(right now only NIFTY is switched on). It works on a **5-minute heartbeat**:
every 5 minutes it takes a fresh photo of the market, scores it, and decides.

"ALERT-ONLY by default" — even a perfect signal only produces an *alert*. Placing
real orders needs three separate safety switches flipped **and** a piece of
broker code that has not been written yet.

```
signal engine:   iof.pipeline.run_signal(snapshot, cfg) -> card   # pure, no I/O
snapshot built:  iof.scan.live.build_snapshot(index, state_dir, cfg)
config:          cfg = iof.config.loader.load()   ;   cohort id = cfg["_stamp"]
```

---

## Part 1 — Data requirements

Every 5 minutes, for each index, the system builds a **snapshot**
(`iof.models.Snapshot`) from the broker (Dhan) API. A snapshot must contain all
of the following, or the scan is refused ("COULD NOT READ" beats a guessed
number).

### 1.1 The option chain — every strike, both call (CE) and put (PE)

Each option quote (`iof.models.OptionQuote`):

```
ltp, prev_close      price now vs yesterday's close
oi, oi_prev          open interest (live contracts) now vs yesterday
bid, ask             best live quotes
bid_qty, ask_qty     sizes behind those quotes
volume               contracts traded today
iv                   implied volatility — the fear/expectation priced in
delta                how much the option moves per 1 point of index move
```

The engine also uses these **derived** values (computed on the quote, no extra data):

```
ltp_change_pct    q.ltp vs q.prev_close, in %
oi_change_pct     OI change %, with a guard so a tiny base can't look huge
ask_bid_ratio     ask_qty / bid_qty  (a lopsided book caps the D2 score)
```

From the whole chain it derives (`iof/data/features.py`):

```
features.pcr(chain)           put OI ÷ call OI   — a quick lean gauge
features.max_pain(chain)      strike where option writers lose the least
features.oi_concentration(..) is the OI real and spread out, or one lumpy strike
```

### 1.2 The index itself

```
spot                 index price right now  (chain payload: data["last_price"])
snap.vix             India VIX now
baselines.vix_prev   yesterday's VIX close        (is fear rising or falling?)
snap.index_candles_5m   today's 5-minute candles of the index
+ ~40 daily candles     -> features.hv30(...)  = how much the index has ACTUALLY
                           moved over ~30 days, and yesterday's high / low / close
```

Each candle (`iof.models.Candle`) is `o, h, l, c, volume, ts`, plus helpers
`body`, `rng`, `body_ratio`, `green`, `red`.

### 1.3 The specific option leg's own candles

Once the system knows which strike + side it might trade, it pulls **that one
option's own 5-minute candles**:

```
snap.option_candles_5m[(strike, side)]      list of Candle for the leg
iof.scan.live._scrip_option_id(...)         resolves the leg's broker id from
                                            the cached state/scrip_master.csv
```

If this fetch fails the snapshot simply carries **no** option candles, and
several checks fail safe (alert, don't trade) rather than inventing data.

### 1.4 Session baselines — captured once, at the first scan of the day

Some signals only make sense *relative to the open*. A 1 p.m. scan comparing IV
to 1 p.m. IV always says "no change". So at the **first scan** the system freezes
(`iof.models.Baselines`, saved to `state/session_<day>.json` by
`iof.scan.session.load_or_capture`):

```
iv_base_ce, iv_base_pe   ATM IV at the open        (D1 measures change vs these)
vix_base, vix_prev       VIX at the open, prior-day VIX
hv30                     30-day realised volatility
y_high, y_low, y_close   yesterday's high / low / close
regime                   the market "weather" — locked for the day (see Part 2)
```

### 1.5 Calendar and data-quality guards

```
iof.util.clock.naive_ist(cfg)     ALL wall-clock reads go through IST here
iof.engine.gates.market_gate(...) weekend / holiday / before 09:15 / after 15:35
                                  / stale snapshot -> not live-eligible
iof.scan.live.load_events(...)    state/events.json — Budget day = sit out;
                                  a big event within 60 min = skip
iof.engine.gates.dq_check(...)    reject absurd IV, impossible prices, wrong
                                  expiry, broken call+put ("straddle") parity
```

### 1.6 Timeframe

**Everything is 5-minute closed candles.** `features.closed(candles)` always
drops the currently-forming bar. No tick logic, no 1-minute logic anywhere.

---

## Part 2 — Signal creation

A scan runs this pipeline (`run_signal`). The result is a **verdict card** (a
dict). The important card keys: `verdict`, `live`, `lots`, `chosen` (the picked
side with its `scores`, `adj`, …), `sides_detail` (both sides), `tier`, `regime`,
`at` (which anti-traps fired), `targets`.

### Step 1 — Regime (the market "weather"), locked for the day

`iof.engine.regime.classify(...)` →

| Regime | Meaning | Effect |
|---|---|---|
| **A** | Volatility **expansion** — VIX above 16, VIX rising, index broke yesterday's range | best conditions |
| **B** | Normal / range | default |
| **C** | Volatility **crush** — average ATM IV down ≥10%, or VIX down ≥7% | **veto**: no fresh entries |

Decided at the first scan and **frozen** all day. Exception: VIX above 20
("panic") forces a re-evaluation. A "what the regime would be right now" shadow
is logged but does **not** drive decisions.

### Step 2 — Gates (hard stops before any scoring)

- **Event gate** (`gates.event_gate`) — budget day → sit out; event within 60 min → skip.
- **Data-quality gate** (`gates.dq_check`) — a fatal data problem → skip.

A gated scan still produces a card and is **still logged** as a SKIP. Nothing is
silently dropped.

### Step 3 — Score both sides across 12 dimensions (max 33 points)

CE and PE are scored **independently** by `iof.pipeline._score_side(...)`, which
calls `d1_iv_change` … `d12_vrp` in `iof/engine/dimensions.py`. Each asks one
question:

| Dim | Max | Plain-English question |
|---|---|---|
| **D1** IV change | 5 | Is implied volatility rising vs the day's baseline? (falling hard = "IV crush", a veto) |
| **D2** OI build-up | 4 | Are traders adding positions in this option's direction (long build-up), or unwinding? |
| **D3** Liquidity | 3 | Enough open interest *and* volume to trade this cleanly? |
| **D4** PCR agreement | 1 | Does the put/call ratio lean the same way as this side? |
| **D5** LTP change | 3 | Has this option's own price already started moving up? |
| **D6** Delta band | 2 | Is this strike close enough to at-the-money (delta ~0.35–0.55)? |
| **D7** Max-pain / PCR | 3 | Before noon: does max-pain sit in our favour? After noon: does PCR? |
| **D8** Regime + time of day | 3 | Is the regime supportive, and is it early enough? (after 13:30 = penalty) |
| **D9** The option's own candles | 2 | Do this leg's last two 5-min candles confirm upward momentum with volume? |
| **D10** Greeks | 3 | Are vega / theta / gamma friendly? (bad vega + bad theta together = a veto) |
| **D11** Spot momentum | 2 | Is the index moving in this side's favour — ideally a range breakout? |
| **D12** VRP (vol risk premium) | 2 | Is VIX cheap vs recent realised volatility (option "cheap"), or expensive? |

Sum of the 12 = the **raw score** for that side.

### Step 4 — Hard skips (a single dimension can disqualify a side)

Deal-breakers: `d1_iv_crush`, `d2_long_unwinding`, `d3_stale_oi` (OI but no
volume), `d10_greeks_hostile`, `d9_bearish_candles`. A side with a hard skip is
out of the running.

### Step 5 — Cluster discount (don't double-count correlated evidence)

`iof.engine.clusters.discount(...)` — if several **related** dimensions all max
out, that's essentially *one* piece of evidence. E.g. D1, D8, D10, D12 (all
"volatility") maxing together discounts up to −3. Same for a "flow" group
(D2, D4, D7) and a "momentum" group (D5, D9, D11).

> **raw score − cluster discount = adjusted score (`adj`)** — the number that
> actually drives the decision.

### Step 6 — Pick the side

The side with the higher `adj` wins (ties broken by which way the index is
moving). If **both** sides have a hard skip, the card is a SKIP.

### Step 7 — Shadow weighted score (logged, not used)

`iof.engine.weights.weighted_adj(...)` re-weights the dimensions by context
(expiry day, closing session, panic, thin liquidity, …). This **`weighted_adj` is
logged for comparison but never decides anything** (`decision_source: static`).

### Step 8 — Tier

`iof.engine.tiers.tier(d1, d2, cfg)`:

| Tier | Requirement | Note |
|---|---|---|
| **T1** | D1 ≥ 4 **and** D2 ≥ 3 | strong volatility + strong flow |
| **T2** | D1 + D2 ≥ 4 | |
| **T3** | everything else | **always SKIP** |

### Step 9 — Decision table (`adj` + tier → verdict + lots)

`iof.engine.tiers.decide(adj, tier, cfg)`:

| `adj` band | Verdict | Lots if T1 | Lots if T2 |
|---|---|---|---|
| 26–33 | ENTER | 2 | 1 |
| 21–25 | ENTER | 2 | 1 |
| 16–20 | ENTER | 1 | 1 |
| 12–15 | WATCH | 0 | 0 |
| below 12 | SKIP | — | — |

### Step 10 — Vetoes and demotions

- Regime **C** → any ENTER becomes **WATCH** ("crush veto").
- **AT4** (`at4_wait_no_follow_through`) — strong IV but the index hasn't moved
  yet → ENTER becomes **WATCH**.

### Step 11 — Conviction gate (what makes a signal *tradeable*, not just an alert)

`iof.engine.tiers.conviction_gate(...)` sets `card["live"]`. It is **true** only
if **all** of:

1. verdict is **ENTER** (after the vetoes above),
2. tier is **T1**,
3. `adj` ≥ **21** — raised to 23 if the option is "expensive" (D12), or 24 if
   three or more risk-flags are set,
4. lots > 0 (T1 gives 1–2; minus 1 if D7 is badly against us),
5. **no anti-trap fired** (Step 12).

Otherwise the card is **LOG-ONLY**: a genuine ENTER signal, recorded, but not to
be traded. (The code labels this `"LOG-ONLY (pre-Gate-1)"` — that text is just a
label; there is **no** hidden "50-trades-first" lock in the decision path.)

### Step 12 — Anti-traps (seven classic fake-outs; any one → LOG-ONLY)

`iof/engine/antitrap.py` — these can only **restrict**, never promote.

| # | Fires when… | The trap it avoids |
|---|---|---|
| **AT1** | option price is *falling* but OI build-up looks strong | the OI "label" is lying about direction |
| **AT2** | D9 < 1 — the option's own candles don't confirm | entering with no price confirmation |
| **AT3** | index is basically flat and D11 = 0 | buying into a dead, mean-reverting tape |
| **AT4** | strong D1 (IV) but the index hasn't moved | early — demotes ENTER to WATCH |
| **AT5** | (WATCH only) the exact 5-min close + volume trigger that must happen before entry | premature entry on a WATCH |
| **AT6** | volume isn't accelerating, or price/momentum/flow aren't all aligned | "kinetic failure" — the move has no engine behind it |
| **AT7** | premium moved far more (or less) than its delta implies, vs the index | premium dislocation / bad fill risk |

### Step 13 — The verdict card is logged

Written to `iof_signals.db` (table `signal_log`) and mirrored to
`logs/signals_<day>.csv` (`signal_csv.py`). The CSV `decision` column is the
human summary: `TAKE` / `LOG-ONLY` / `WATCH` / `SKIP` / `SIT-OUT`.

**Vocabulary recap**

| Term | Meaning |
|---|---|
| **ENTER (live)** | full checklist passed — a real position is warranted |
| **ENTER (LOG-ONLY)** | real ENTER signal, but a gate/anti-trap blocked it — alert only |
| **WATCH** | close, but needs a specific trigger (AT5) before entry |
| **SKIP** | no trade |
| **SIT-OUT** | regime C or an event veto — deliberately flat; "sitting out is a position" |

---

## Part 3 — The trade

### 3.1 What the engine *would* do (native target/stop logic)

`iof.engine.targets.compute(...)` produces `card["targets"]`.

**Entry** ≈ the chosen option's LTP at signal time (`card["entry_ref"]`).

**Targets (T1 / T2 / T3)** — one method is chosen automatically:

| Method | Used when | How targets are set |
|---|---|---|
| **STRADDLE** | before noon, cheap option, small gain so far | fractions of the ATM straddle price added to entry |
| **CANDLE** | otherwise, if 3 closed 5-min candles exist | multiples of the recent average candle range (or body) |
| **FLOOR** | not enough candle data | targets start at entry, lifted only by the floors |

Then universal **floors** (a target must be at least ₹X or Y%), a **net-cost
floor** (₹750 per lot so a win covers costs), a cap on T1, and strict ordering
(T3 > T2 > T1 > entry).

**Stops**

- **Backup premium SL** — 78% of entry if 3+ days to expiry, else 85% (risk
  ~15–22% of the premium).
- **Spot SL** — evaluated on the **5-minute close only** (a deliberate stop-hunt
  guard, never on a tick). Breakout → sits at yesterday's extreme; else 0.4% away.

**Booking ladder** (`iof.execution.position_manager.Position.on_5m_close`)

1. Close past **T1** → sell **50%**, stop → **breakeven**.
2. Close past **T2** → sell **25%** more, stop → **T1**.
3. Remainder runs to **T3** or is flattened at **EOD 15:25**.

The **effective stop is always `max(structural, trailing)`** and only ratchets
*up* — booking never loosens it. The trail arms after ₹1,500 open profit, steps
₹500 at a time.

**Risk overlay** (`iof.execution.risk.RiskState.pre_order_check`, before every entry / add)

- Daily **soft lock** (−₹10,000): no new risk, scanning continues, stays tripped.
- Daily **hard flat** (−₹25,000) or a 3-loss streak: flatten, stop ordering.
- **Profit circuit** (+₹60,000): stop taking new risk.
- 2-loss streak → **half size**. 15-min **cooldown** per index after an exit.
  Re-entry on the same side must fire at a *higher* `adj` than the last.
- A file `state/KILL` blocks all orders instantly.

**Live orders are not wired.** `iof/data/dhan.py` has no order endpoint and the
"live" branch of `OrderManager.place` returns `FAILED: live adapter not wired`.
So today the engine can only ever **paper**.

### 3.2 What we are actually paper-trading right now (`paper_bracket.py`)

A deliberately simple experiment that **ignores the native targets** and tests
one fixed bracket:

- On a **clean live signal** (`card["live"]` true — the full Part 2 checklist),
  open **10 lots** of the chosen side's ATM option at its LTP.
- **Target = entry + ₹4**, **Stop = entry − ₹10** (on the option premium).
- Each later 5-min scan, walk that leg's own closed candles since entry
  (`Bracket.check`):
  - candle **high ≥ target** → **TARGET** (exit at target),
  - candle **low ≤ stop** → **STOP** (exit at stop),
  - **both inside one 5-min candle** → **AMBIGUOUS** (order unknowable — exit at
    that candle's close, flagged),
  - still open at **15:25 IST** → **EOD** flat.
- **One position per index at a time**; after it closes the next clean signal can
  re-enter. Open positions persist in `paper_bracket.db` and reload on restart.
- P&L = (exit − entry) × 10 × 65 (NIFTY lot size). So target ≈ **+₹2,600**,
  stop ≈ **−₹6,500** — a ~1 : 2.5 reward:risk whose hit-rate this test measures.

View: `python3 paper_bracket.py --report`.

### 3.3 The averaging ladder (operator, 2026-09-27) — a SECOND experiment

Runs **alongside** 3.2, not instead of it, with its own log
(`logs/<strategy>_ladder_<day>.csv`). Also simulated — it places no orders.
Full rationale and the boundaries that were decided rather than stated: **F-115**.

- **Buys one strike IN the money, not ATM** (operator, 2026-09-27; F-116): a CE
  signal buys ATM−50, a PE signal ATM+50. **Scoring is unaffected** — all twelve
  dimensions, the anti-traps and the native targets still read the ATM row. If
  that offset strike is missing or unpriceable, the trade is **refused**; it
  never falls back to ATM. `strategy_params.iof.ladder.strike_selection`.
  The 3.2 bracket above still trades ATM.
- Opens on any card whose **verdict is ENTER** — *including LOG-ONLY*, unlike
  3.2, which needs `card["live"]`. The two experiments therefore see different
  populations, which is the point of logging them separately.
- **Target = avg_entry + Rs3**, **Stop = avg_entry − Rs8**, both on the premium.
- A stop hit **averages down**: the same 10 lots are added at the stop price, the
  average entry is recomputed, and target/stop are re-struck off the new average.
  At most **3 adds**; the **4th stop flattens** the whole position.
- Same candle arbitration as 3.2 (target + stop in one 5m bar → `AMBIGUOUS`,
  settled at that bar's close). One event per candle.
- One position at a time; still open at session end → flat at the last price the
  feed gave us, or a `REFUSED` row if it gave none.

### 3.4 The side-divergence override (operator, 2026-09-27)

`|adj_CE − adj_PE| ≥ 10` **and** the chosen side's `adj > 15` promotes the chosen side to a **live ENTER** regardless
of tier (T3 included) and of the decision band in Step 11. Anti-traps (Step 12)
still veto it — they can only restrict, never promote — and a hard-skipped leg is
never rescued. `strategy_params.iof.spread_rule`; see **F-114**.

**This changed the config stamp on 2026-09-27: a new cohort starts there (Part 5).**

---

## Part 4 — Why a quiet day produces zero trades

On a range day (regime B, VIX low, index pinned, no follow-through) the scores
land around `adj` 15–20, the tier is often not T1, and AT2 / AT6 fire because the
option's own candles and volume don't confirm. Every card comes out **LOG-ONLY**
or **SKIP**. That is the design: it is built to catch **volatility-expansion
breakouts**, which simply don't occur most 5-minute windows. Doing nothing is the
correct output.

A clean live entry appears when, in the same 5-minute window: IV is rising
(D1 ≥ 4), traders are building OI in that direction (D2 ≥ 3), the index is
breaking in that direction (D11), the option's own candles are green on rising
volume (D9 ≥ 1, so AT2/AT6 clear), and `adj` clears 21. The `expansion` self-test
mock (`python3 run.py expansion`) is exactly this case and produces
`LIVE ENTER x2`.

---

## Part 5 — The "cohort" rule (important for interpreting results)

Every threshold lives in `iof/config/params.yaml`. The loader hashes that file
into a **stamp** (e.g. `2.0.1+5a9d8905`). **Changing any byte of the config
changes the stamp**, which starts a **new cohort** of results. Numbers from
different stamps must **never be pooled** — the stamp is the boundary of "the
same strategy". Predictive changes (bands, weights, thresholds, the decision
table) also require a `meta.version` bump and are never made the same day as the
observation that motivated them.
