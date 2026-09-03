# Writing a strategy

A strategy is **one file** that implements six methods. The framework handles
data, features, orders, risk, persistence and the runtime; you write the
decision.

Read `docs/GUARDRAILS.md` before your first commit. This document is the how;
that one is the non-negotiable.

---

## 1. The shape

```python
from algoframework.core.contracts import Decision, FeatureRequirements, Verdict
from algoframework.core.modes import Mode
from algoframework.strategies.base import SessionContext, StrategyBase, StrategyState


class MyStrategy(StrategyBase):
    name = "my_strategy"      # goes into OrderRequest.strategy_tag (SEBI algo ID)
    version = "0.1.0"         # bump on any change that alters a decision

    def required_features(self) -> FeatureRequirements:
        return FeatureRequirements(
            required=frozenset({"spot_move_pct"}),
            optional={"pcr": "sizing stays at the base lot"},
        )

    def cleared_modes(self) -> frozenset[Mode]:
        return frozenset({Mode.PAPER})

    def on_session_start(self, ctx: SessionContext) -> StrategyState:
        return StrategyState(data={"threshold": ctx.params.get("threshold", 0.3)})

    def evaluate(self, snap, feats, state) -> Decision:
        ...

    def on_fill(self, fill, pos, state) -> StrategyState:
        return state.with_(traded=True)


def build() -> MyStrategy:
    return MyStrategy()
```

`StrategyBase` is optional convenience — `Strategy` is a Protocol, so any object
with these members qualifies. Subclassing only saves you writing the two methods
most strategies do not need.

Two complete working examples live in the tree:
`strategies/example/strategy.py` (minimal) and
`strategies/supertrend_scalper/strategy.py` (indicators, IV, exit plan).

---

## 2. What you get, and what you do not

`evaluate()` receives exactly three things.

### `snap: Snapshot`

| Field | |
|---|---|
| `underlying` `spot` `vix` | `vix` may be `None` |
| `chain` | `{(strike, "CE"\|"PE"): OptionQuote}` — use `snap.quote(strike, "CE")` |
| `candles` | `{"1m": (...), "5m": (...)}` — **CLOSED bars only** |
| `market_mode` | `NORMAL` · `OFF_HOURS` · `STALE` · `CLOSED` |
| `ts` | IST, from the injected clock. **This is your only clock.** |

`OptionQuote` carries `ltp`, `prev_close`, `bid`, `ask`, `bid_qty`, `ask_qty`,
`oi`, `oi_prev`, `volume`, plus four derived properties: `mid`,
`spread_pct`, `ltp_change_pct`, `ask_bid_ratio`.

Optional fields are genuinely optional — `None` means the source could not
supply it. **It is never a stand-in for zero.**

### `feats: FeatureFrame`

```python
feats.get("pcr")        # value or None — use when absence is acceptable
feats["pcr"]            # raises if unavailable — use when it is not
feats.has("pcr")
feats.degraded_inputs   # names of everything that could not be computed
```

`feats["x"]` raising rather than returning `None` is deliberate: a silent `None`
is indistinguishable from a measured zero.

Features currently available:

| Feature | Notes |
|---|---|
| `atm_strike` `pcr` `max_pain` `straddle` `oi_concentration_atm` | from the chain alone |
| `spot_move_pct` | needs yesterday's close |
| `supertrend` | needs 5m candles; returns a `SupertrendPoint` |
| `iv` | ATM IV in **percentage points**; needs the `pricing:` config (F-013) |

Add your own in `features/standard.py` as a `FeatureSpec`. Each one declares
`requires`, what `degrades` without it, and a `source` citation.

### `state: StrategyState`

Frozen. Return a new one from `on_fill()`; never mutate:

```python
return state.with_(last_entry_bucket=bucket, open_position=True)
```

### What you do NOT get

| Not passed | Why |
|---|---|
| `Mode` | You cannot know whether you are paper or live, so you cannot behave differently (I9) |
| `Clock` | Time is `snap.ts` |
| Broker, DB, network | Same snapshot + same config = identical card, forever (I1) |

**This is enforced.** `tools/lint` fails any commit inside `strategies/` that
imports `os`, `random`, `httpx`, `time`, `pathlib`, `subprocess`, or calls
`datetime.now()`, `open()`, `print()`. Run `make lint` before committing.

---

## 3. Returning a decision

```python
Decision(
    verdict=Verdict.ENTER,     # ENTER · WATCH · SKIP · SIT_OUT
    side=Side.CE,
    instrument=instrument,     # from the chain; carries the runtime lot size
    size_lots=1,
    exit_plan=ExitPlan(...),   # or None
    degraded_inputs=feats.degraded_inputs,
    reasoning={...},           # opaque to the framework, persisted verbatim
    config_stamp=state.data["config_stamp"],
    live_eligible=False,
)
```

### `reasoning` is where you explain yourself

The framework never interprets it and stores it whole. Put everything a person
would need at 09:20 on a bad morning: the inputs you read, the thresholds you
compared them against, and why the answer came out as it did. Six months later
this is the only record of what you were thinking.

### `live_eligible` is the important one

It defaults to `False`, and a non-ENTER card cannot set it True.

Setting it `True` is what asks the framework for real money. A card can read
`ENTER` and still be `live_eligible=False` — "I would take this, but not with
capital." That is the single most valuable de-risking mechanism available; use
it freely while a strategy is young.

### SKIP is not a non-answer

A SKIP card is persisted in full, with its reasoning and degraded inputs. Skips
are evidence: they are how you later distinguish "the edge did not appear" from
"the feed was broken". Return them freely and say why.

---

## 4. Declaring what you need

`required_features()` is checked **once, at session start**, against what the
source honestly declares.

- **required** — absent → the session refuses to start, loudly, at 09:00.
- **optional** — absent → the session runs, the name lands in
  `degraded_inputs` on every card, and the string you wrote is the explanation.

Declare a feature `required` when a strategy without it would silently produce
SKIPs that look like a quiet market rather than a broken feed. That distinction
is the whole reason this contract exists.

```python
FeatureRequirements(
    required=frozenset({"supertrend", "iv", "atm_strike"}),
    optional={"spread_pct": "the spread guard cannot run; entries are unfiltered"},
)
```

`cleared_modes()` returns the empty set by default. **Nothing clears itself for
live.** Returning `{Mode.PAPER}` is the normal state for a long time.

---

## 5. Parameters and the config stamp

Parameters arrive via `ctx.params` in `on_session_start()`:

```python
def on_session_start(self, ctx: SessionContext) -> StrategyState:
    return StrategyState(data={
        "lot_size": ctx.lot_size,               # resolved at runtime, never hardcoded
        "config_stamp": ctx.config_stamp,
        "threshold": float(ctx.params.get("threshold", 0.30)),
    })
```

`SessionContext` also gives you `trade_date`, `underlying`, `session_capital`
and `baselines`.

**Every parameter is hashed into the config stamp.** Changing one starts a new
cohort, and metrics are never pooled across stamps (I8). That is correct — a
different threshold is a different strategy — but it means Gate-1's "50 closed
trades on ONE stamp" resets. Change parameters deliberately, not casually.

**Never hardcode a lot size, security id or expiry.** They come from the scrip
master at runtime. NIFTY's lot size is 65 today; it was 75 recently.

---

## 6. Rules that will bite you

**Never turn absence into a number.** `value or 0.0`, `x if x else 0` and
`d.get(k, 0.0)` are lint failures. If a value is missing, return `None`, skip,
or say so in `reasoning`. A fabricated figure corrupts the validation set
permanently and is worse than a crash.

**The forming bar does not exist.** `snap.candles` holds closed bars only, by
construction. An indicator computed on a forming bar repaints.

**Stops evaluate on 5m closes.** Your `ExitPlan` levels are checked by
`StopEvaluator` against bar **closes**, never ticks or wicks — that is the
stop-hunt guard. A hold shorter than one bar cannot be stopped out; use
`ExitPlan.max_hold_seconds` and know that the timer, not the stop, is your exit.

**Positions come from fills.** `on_fill()` gives you the broker's truth. There
is no path by which your signal price becomes a position.

**Check the spread before you trade through it.** On a live NIFTY chain the
median ATM ±2 spread was **23.7 bps**. A target smaller than that is under water
on entry.

---

## 7. Register and run

```python
from algoframework.core.registry import REGISTRY
from algoframework.strategies.my_strategy.strategy import build

REGISTRY.register("my_strategy", build)
```

```bash
make check                                    # lint proves purity
python -m algoframework.cli.preflight
python -m algoframework.cli.run_paper --strategy my_strategy --eod-flat 15:15
```

Then read the evidence back:

```sql
SELECT verdict, COUNT(*) FROM decisions WHERE session_id = '<id>' GROUP BY verdict;
SELECT reasoning FROM decisions WHERE verdict = 'enter' LIMIT 5;
```

---

## 8. Testing it

Strategies are pure, so a test is a snapshot in and a decision out — no clock,
no broker, no network:

```python
def test_it_skips_below_the_threshold(snap, frame):
    s = MyStrategy()
    state = s.on_session_start(context(threshold=0.30))
    d = s.evaluate(snap, frame, state)
    assert d.verdict is Verdict.SKIP
    assert d.reasoning["spot_move_pct"] < 0.30
```

Test the **refusals**, not just the happy path. For every rule, write the case
that makes it decline and assert on the reason. Use the real payload fixtures in
`tests/fixtures/dhan/` — a strategy that has only ever seen synthetic data has
not been tested.

Assert on `reasoning` as well as on the verdict. A card that skips for the wrong
reason is a bug that a verdict-only test cannot see.

---

## 9. When the specification is unclear

Write it in `docs/FINDINGS.md` and ask. Do not guess.

A documented open question is cheap and permanent; a silent assumption is
expensive and invisible. This has been paid for repeatedly here — see F-082
(a guessed field name destroyed a live credential), F-092 (a guessed timestamp
convention would have made every quote read 5.5 hours in the future), F-102 (two
individually correct components with nothing between them).
