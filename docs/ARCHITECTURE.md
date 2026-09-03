# ARCHITECTURE

Read before writing any module. Interface signatures here are close to final — deviating from them needs a conversation, not a commit.

---

## 1. THE ONE IDEA

**Backtest, paper and live are the same system with different adapters at each end.**

```
   DATA SOURCE                    STRATEGY                    BROKER
   ┌──────────────┐                                    ┌──────────────┐
   │ DhanWS       │──┐                              ┌──│ PaperBroker  │
   │ DhanREST     │──┼─► Snapshot ─► Features ─► Decision │ DhanBroker   │
   │ Replay(stub) │──┘                              └──│ Backtest(stub)│
   └──────────────┘                                    └──────────────┘
                         ▲                                    ▲
                         └────── Clock (Real | Sim) ──────────┘
```

The strategy layer is identical in all three. It receives no `Mode`, no `Clock`, no I/O handle. It cannot tell where it is running.

Everything else in this document exists to protect that property.

---

## 2. MODULE TREE

```
algoframework/
  core/
    contracts.py        MarketEvent · Snapshot · FeatureFrame · Decision · Order · Fill · Position
    clock.py            Clock protocol · RealClock(IST) · SimClock
    config.py           Pydantic models · loader · sha256[:8] stamp
    capability.py       Availability · SourceCapabilities · FeatureRequirements · check()
    modes.py            Mode enum · cleared_modes gate
    registry.py         strategy plugin discovery + registration
    errors.py           typed exceptions; every refusal carries a reason code

  data/
    scripmaster.py      instrument resolution · lot size (runtime, never hardcoded) · security IDs
    sources/
      base.py           DataSource protocol · capabilities()
      dhan_ws.py        binary feed decode · subscribe · reconnect with gap logging
      dhan_rest.py      option chain poller (3s throttle) · historical · quotes
      replay.py         STUB — interface only, raises NotImplementedError
    normalize.py        broker payload → canonical
    barbuilder.py       1s / 1m / 5m · forming bar inaccessible by construction
    staleness.py        snapshot age gate (300s), checked AFTER the pull

  features/
    base.py             FeatureSpec · FeatureEngine · incremental state
    guards.py           every named None→value guard, registered with its source citation
    pricing.py          Black-Scholes: IV solve (Brent) · delta · gamma · vega · theta
    chain.py            pcr · max_pain · oi_concentration · OI guards
    candles.py          closed() · body_ratio · vol_velocity
    session.py          baselines: iv_base, vix_base, hv30, y_high/low/close, regime lock

  strategies/
    base.py             Strategy protocol
    example/            minimal non-trading demo plugin
    <name>/             a strategy plugin, supplied separately
      params.yaml       every threshold; hashed into the stamp
      strategy.py       implements Strategy protocol

  risk/
    capital.py          resolve % → rupees at session start
    limits.py           per-trade cap · daily locks · profit circuit
    overlay.py          soft/hard lock · streak · cooldown · kill file · halts
    sizing.py           lots · size_factor · adds (flag-gated, default off)

  execution/
    broker/
      base.py           Broker protocol · BrokerCapabilities
      paper.py          live prices, simulated fills at ref ± 0.05%
      dhan.py           real orders · tagged · idempotent
      backtest.py       STUB — interface only
    order_manager.py    state machine · idempotency · ack-timeout poll · bounded chase
    position_manager.py fills → position · trail · booking ladder
    stop_evaluator.py   subscribes to BarClose(5m) ONLY
    reconcile.py        broker truth sync on startup + every 60s
    ops_limiter.py      token bucket: 5 OPS · 250/min · 7000/day

  runtime/
    session.py          preflight → baselines → scan loop → EOD flat
    scheduler.py        on_tick / on_bar_close / on_schedule
    heartbeat.py        liveness · feed staleness · alerting

  persistence/
    schema.sql          full DDL
    migrations/         versioned, applied at startup
    decision_log.py     cards + snapshots
    order_log.py        orders · fills · positions
    audit.py            hash-chained append-only

  observability/
    logging.py          structlog → JSON lines
    metrics.py          latency histograms · counters
    alerts.py           notify on heartbeat loss, lock trip, reject storm

  cli/
    preflight.py scan.py run_paper.py run_live.py selftest.py dump.py cohort_audit.py
```

---

## 3. CORE CONTRACTS

All frozen dataclasses. Immutability removes an entire class of "who mutated this" bugs.

### 3.1 Availability and quotes

```python
class Availability(Enum):
    AVAILABLE   = "available"
    UNAVAILABLE = "unavailable"   # source cannot provide — NEVER coerce to 0.0
    DERIVED     = "derived"       # framework computes it (e.g. IV via BSM)

@dataclass(frozen=True)
class OptionQuote:
    security_id: str
    underlying:  str
    strike:      float
    option_type: Literal["CE", "PE"]
    expiry:      date
    ltp:         float
    prev_close:  Optional[float]
    bid:         Optional[float]
    ask:         Optional[float]
    bid_qty:     Optional[int]
    ask_qty:     Optional[int]
    oi:          Optional[int]
    oi_prev:     Optional[int]
    volume:      Optional[int]
    iv_broker:   Optional[float]   # logged as cross-check; NEVER reaches a strategy
    ts_exchange: datetime
    ts_receive:  datetime
```

Derived properties, including the out-of-band sentinels:

| Property | Formula | Edge case |
|---|---|---|
| `ltp_change_pct` | `(ltp − prev_close)/prev_close × 100` | `prev_close ≤ 0` → `0.0` |
| `mid` | `(bid+ask)/2` | either ≤ 0 → `ltp` |
| `spread_pct` | `(ask−bid)/mid × 100` | invalid book → **999.0** |
| `ask_bid_ratio` | `ask_qty/bid_qty` | `bid_qty ≤ 0` → **999.0** |

The `999.0` sentinels are deliberate: they are out-of-band values that fail every downstream threshold rather than passing quietly. Do not "clean them up".

### 3.2 Snapshot

```python
@dataclass(frozen=True)
class Snapshot:
    underlying:   str
    spot:         float
    vix:          Optional[float]
    chain:        Mapping[tuple[float, str], OptionQuote]
    candles:      Mapping[str, tuple[Candle, ...]]   # CLOSED bars only
    market_mode:  MarketMode          # NORMAL | OFF_HOURS | STALE | CLOSED
    ts:           datetime            # IST, from the injected Clock
    source_caps:  SourceCapabilities
```

`market_mode` is **required**, not optional. This closes defect A3 structurally: no order exists without a snapshot, and no snapshot exists without a market mode.

### 3.3 Strategy

```python
class Strategy(Protocol):
    name: str
    version: str

    def required_features(self) -> FeatureRequirements: ...
    def cleared_modes(self)     -> frozenset[Mode]: ...
    def on_session_start(self, ctx: SessionContext) -> SessionState: ...
    def evaluate(self, snap: Snapshot, feats: FeatureFrame,
                 state: StrategyState) -> Decision: ...
    def on_fill(self, fill: Fill, pos: Position,
                state: StrategyState) -> StrategyState: ...
```

No `Mode`, no `Clock`, no I/O handle. By design.

### 3.4 Decision

```python
@dataclass(frozen=True)
class Decision:
    verdict:         Verdict            # ENTER | WATCH | SKIP | SIT_OUT
    side:            Optional[Side]
    instrument:      Optional[Instrument]
    size_lots:       int
    exit_plan:       Optional[ExitPlan]
    live_eligible:   bool                # a strategy can say ENTER but not with real money
    degraded_inputs: tuple[str, ...]     # named, never silent
    reasoning:       Mapping[str, Any]   # opaque; logged verbatim
    config_stamp:    str
```

`reasoning` is **opaque to the framework**. A strategy puts whatever explains the card in there — dimension scores, discounts, tier, risk flags, shadow scores. The framework persists it and never interprets it.

`live_eligible` lets a strategy say "ENTER, but not with real money" and the framework honours it. This is the single most valuable de-risking mechanism in the system.

### 3.5 Broker

```python
class Broker(Protocol):
    def capabilities(self)             -> BrokerCapabilities: ...
    def place(self, req: OrderRequest) -> OrderAck: ...
    def modify(self, oid: str, **kw)   -> OrderAck: ...
    def cancel(self, oid: str)         -> OrderAck: ...
    def order_status(self, oid: str)   -> OrderStatus: ...
    def positions(self)                -> tuple[Position, ...]: ...
    def fills(self, since: datetime)   -> tuple[Fill, ...]: ...

@dataclass(frozen=True)
class OrderRequest:
    instrument:      Instrument
    side:            Literal["BUY", "SELL"]
    qty:             int
    order_type:      Literal["LIMIT", "MARKET", "SL", "SL-M"]
    price:           Optional[float]
    idempotency_key: str
    strategy_tag:    str    # SEBI algo ID — NO DEFAULT
```

`strategy_tag` having no default is the compliance mechanism. An untagged order is not rejected — it cannot be constructed.

---

## 4. CAPABILITY CONTRACT

How one strategy goes live while another only paper-trades, without either running on invented data.

```python
@dataclass(frozen=True)
class FeatureRequirements:
    required: frozenset[str]            # absent → refuse
    optional: Mapping[str, str]         # feature → what degrades without it

@dataclass(frozen=True)
class SourceCapabilities:
    granularity: timedelta
    fields:      Mapping[str, Availability]

def check(strategy, source, mode) -> RunPlan:
    """RUN | RUN_DEGRADED(named inputs) | REFUSE(specific reason)"""
```

Evaluated **once at session start**, before the first tick.

| Outcome | Meaning |
|---|---|
| `RUN` | Every required feature available |
| `RUN_DEGRADED` | An optional feature missing. Named in `Decision.degraded_inputs` on every card and every persisted row |
| `REFUSE` | A required feature missing, or mode not in `cleared_modes()`. Startup fails loudly |

Refusals are specific:

```
REFUSE: strategy=example mode=BACKTEST source=dhan_history
  required feature 'ask_bid_ratio' → source reports UNAVAILABLE
```

---

## 5. DATA FLOW

### 5.1 Live / paper session

```
09:00  preflight (four layers, all must pass)
         token · scrip master + lot size · feed connectivity · DB migration + stamp
09:10  connect feed, subscribe, warm caches
09:15  capture session baselines → persist to state/session_YYYYMMDD.json
         iv_base_ce/pe · vix_base/prev · hv30 · y_high/low/close · regime (LOCKED)
       capability check → RUN | RUN_DEGRADED | REFUSE
──── scan loop ────
       tick → normalize → BarBuilder
       on schedule (or event) → assemble Snapshot
         market gate → staleness (checked AFTER pull) → event gate → DQ gate
       FeatureEngine.compute(snapshot)      ← incremental, closed bars only
       Strategy.evaluate(snap, feats, state) ← PURE
       persist card + snapshot ALWAYS (including SKIP / SIT_OUT)
       if verdict==ENTER and live_eligible:
           risk overlay gate → sizing → OrderManager.place() → OPS limiter → broker
       on BarClose(5m): StopEvaluator → exits, trail, booking ladder
       every 60s: reconcile against broker truth
15:15  EOD flat
15:30  engine stop
15:35  EOD outcome walk (dual basis: r_touch / r_close)
```

**Baselines persist to disk** because the three scheduled scans are separate processes. Without persistence, D1 reads ≈ 0 all day.

### 5.2 Snapshot assembly

Two sources with different characteristics, merged with per-component staleness:

| Source | Provides | Cadence |
|---|---|---|
| `dhan_ws` | LTP, depth, bid/ask qty, OI, speed | sub-second |
| `dhan_rest` (chain) | full-chain OI, broker IV, all strikes | 1 per 3s (hard limit) |

Neither is authoritative alone. The assembler records the age of each component and the staleness gate applies to the oldest.

---

## 6. PERSISTENCE

Every table carries `config_stamp`.

| Table | Contents | Purpose |
|---|---|---|
| `sessions` | date, index, baselines, regime, capital at open, stamp, capability plan | Cohort anchor |
| `snapshots` | full canonical snapshot, compressed | **Replay substrate** |
| `decisions` | verdict, side, 12 dim scores, raw/disc/adj, tier, flags, traps, shadow score, `regime_shadow_intraday`, degraded inputs, full reasoning JSON, snapshot FK | Every card, incl. SKIP |
| `orders` | request, ack, state transitions, idempotency key, strategy tag, latencies | |
| `fills` | broker truth | Position source |
| `positions` | reconstructed from fills; trail history | |
| `outcomes` | dual basis `r_touch` / `r_close`, exit label, ambiguity flag | Gate-1 input |
| `audit` | hash-chained, append-only | 5-year compliance |
| `heartbeats` `errors` | liveness, failures | |

**`snapshots` + `decisions` together are why the future backtester can replay live evidence.** Without both, the first six months of live decisions become unverifiable. Never make `snapshots` optional to save space — at these volumes it is a few GB per year.

All tables are append-only. Corrections are new rows.

---

## 7. THE SEAMS — built now, used later

Deferred work whose interfaces exist in v1 so adding it later is not a rewrite.

| Deferred | Seam in v1 | Later cost |
|---|---|---|
| Backtest engine | `Broker` protocol + `BacktestBroker` stub; `SimClock`; `DataSource` + `ReplayAdapter` stub | ~3 weeks |
| CSV→Parquet ETL | Canonical schema **is** the target format | ~2–3 weeks |
| Portfolio-level risk | Overlay is a gate on the order path; a portfolio gate slots in front | ~1.5 weeks |
| Adverse adds | Flag + three implemented behaviours | Config change |
| More indices | Nothing NIFTY-specific outside `params.yaml` and scrip resolution | Days |
| More strategies | Plugin registry + capability contract | Per strategy |

These seams cost about two days in Phases 0–1. Everything **not** on this list gets no speculative generality — see `docs/WORKFLOW.md` §5.

---

## 8. KNOWN FAILURE MODES — DESIGNED OUT

Five CRITICAL defects (A1–A5) were found in an earlier options-trading build. That build is not being carried forward, but the failure modes are real and easy to reproduce accidentally. Each is designed out structurally, so it cannot appear in the first place.

| ID | Failure mode | Structural prevention |
|---|---|---|
| **A1** | Adverse add leaves latched trail above add price → immediate stop-out; `structural_sl` never re-bases | Behind `execution.adverse_adds.enabled`, **default false**. Three behaviours implemented and switchable. Ruling deferred |
| **A2** | Stops evaluated on ticks | `StopEvaluator` accepts a `BarCloseStream`, not an event bus. Tick evaluation is a type error |
| **A3** | Runner ignores `market_mode` | Required field on `Snapshot`; no order exists without one |
| **A4** | No DB migration; crash mid-scan against a pre-existing DB | Versioned migrations applied at startup |
| **A5** | Runner bypasses the risk overlay | Overlay is a gate inside `OrderManager.place()`, unreachable around |

---

## 9. TWO ENVIRONMENTS

| | Live/paper | Research |
|---|---|---|
| Host | Mumbai VPS, static IP | Local workstation |
| Purpose | Execution only | Future backtest, ETL, analysis |
| Storage | ~10 GB | TBs |
| Why | Latency + SEBI static-IP requirement | Cheap NVMe beats cloud block storage |

Same codebase, different adapters and configs. The research environment is not built in v1 but the split informs every deployment decision.