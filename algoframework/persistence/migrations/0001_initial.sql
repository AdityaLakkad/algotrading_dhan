-- 0001_initial
--
-- ARCHITECTURE.md section 6. Every table carries config_stamp: the stamp IS
-- the cohort boundary (GUARDRAILS.md I8) and metrics are never pooled across
-- stamps.
--
-- ALL TABLES ARE APPEND-ONLY. GUARDRAILS.md section 2 rule 9: never delete or
-- rewrite a row in decisions, orders, fills or audit. Corrections are new rows.
-- Triggers below enforce that at the database level rather than by convention,
-- because "we agreed not to" does not survive a 15:20 incident.

PRAGMA foreign_keys = ON;

-- --------------------------------------------------------------------------
-- sessions -- the cohort anchor
-- --------------------------------------------------------------------------
CREATE TABLE sessions (
    session_id       TEXT PRIMARY KEY,
    trade_date       TEXT NOT NULL,              -- ISO date, IST
    underlying       TEXT NOT NULL,
    config_stamp     TEXT NOT NULL,

    -- Baselines. IOF_MANUAL.md section 4, captured once and persisted because
    -- the scheduled scans are separate processes; without this D1 reads ~0 all
    -- day.  NULL means NOT CAPTURED -- never 0.0 (GUARDRAILS.md I4).
    iv_base_ce       REAL,
    iv_base_pe       REAL,
    base_late        INTEGER NOT NULL DEFAULT 0, -- captured after 09:30
    vix_base         REAL,
    vix_prev         REAL,
    hv30             REAL,
    y_high           REAL,
    y_low            REAL,
    y_close          REAL,
    regime           TEXT,                       -- A | B | C, locked

    -- PLAN.md Phase 4: capital resolves once at session start and is stamped
    -- INTO the session record. Deliberately NOT part of config_stamp -- see
    -- core/config.py and docs/FINDINGS.md F-061.
    capital_at_open  REAL,

    mode             TEXT NOT NULL,              -- backtest | paper | live
    armed            INTEGER NOT NULL DEFAULT 0,
    capability_plan  TEXT,                       -- JSON: RunPlan
    started_at       TEXT NOT NULL,
    ended_at         TEXT
);
CREATE INDEX idx_sessions_date_stamp ON sessions (trade_date, config_stamp);

-- --------------------------------------------------------------------------
-- snapshots -- THE REPLAY SUBSTRATE
--
-- ARCHITECTURE.md section 6: "snapshots + decisions together are why the
-- future backtester can replay live evidence. Without both, the first six
-- months of live decisions become unverifiable. Never make snapshots optional
-- to save space -- at these volumes it is a few GB per year."
-- --------------------------------------------------------------------------
CREATE TABLE snapshots (
    snapshot_id      TEXT PRIMARY KEY,
    session_id       TEXT NOT NULL REFERENCES sessions(session_id),
    config_stamp     TEXT NOT NULL,
    ts               TEXT NOT NULL,              -- IST, from the injected Clock
    underlying       TEXT NOT NULL,
    spot             REAL NOT NULL,
    vix              REAL,
    market_mode      TEXT NOT NULL,              -- required; closes defect A3
    payload          BLOB NOT NULL,              -- zlib(JSON) canonical snapshot
    payload_sha256   TEXT NOT NULL,
    created_at       TEXT NOT NULL
);
CREATE INDEX idx_snapshots_session_ts ON snapshots (session_id, ts);

-- --------------------------------------------------------------------------
-- decisions -- EVERY card, including SKIP and SIT_OUT
--
-- IOF_MANUAL.md section 1: "Sitting out is a position. A SKIP is evidence, and
-- is logged in full." GUARDRAILS.md I7: scanning and card persistence continue
-- under every lock state.
-- --------------------------------------------------------------------------
CREATE TABLE decisions (
    decision_id      TEXT PRIMARY KEY,
    session_id       TEXT NOT NULL REFERENCES sessions(session_id),
    snapshot_id      TEXT NOT NULL REFERENCES snapshots(snapshot_id),
    config_stamp     TEXT NOT NULL,
    ts               TEXT NOT NULL,

    verdict          TEXT NOT NULL,              -- enter | watch | skip | sit_out
    side             TEXT,                       -- CE | PE
    security_id      TEXT,
    strike           REAL,
    size_lots        INTEGER NOT NULL DEFAULT 0,
    live_eligible    INTEGER NOT NULL DEFAULT 0, -- generalises IOF's LOG-ONLY

    -- Twelve dimension scores, one column each. Columns rather than JSON so
    -- Gate-1's per-dimension correlation with r_close is a query, not a parse.
    d1 INTEGER, d2 INTEGER, d3  INTEGER, d4  INTEGER,
    d5 INTEGER, d6 INTEGER, d7  INTEGER, d8  INTEGER,
    d9 INTEGER, d10 INTEGER, d11 INTEGER, d12 INTEGER,

    raw_score        REAL,
    cluster_discount REAL,
    adj_score        REAL,
    tier             TEXT,                       -- T1 | T2 | T3
    live_min         REAL,
    shadow_weighted  REAL,
    regime           TEXT,
    -- IOF_MANUAL.md section 5 / open item H4: what a re-classification would
    -- say. Logged on every card so the lock question is settled by evidence.
    regime_shadow_intraday TEXT,

    risk_flags       TEXT,                       -- JSON array
    traps_fired      TEXT,                       -- JSON array
    skip_reasons     TEXT,                       -- JSON array, both sides
    degraded_inputs  TEXT,                       -- JSON array; named, never silent
    reasoning        TEXT NOT NULL,              -- JSON, opaque, verbatim

    t1 REAL, t2 REAL, t3 REAL,
    backup_sl REAL, r REAL, spot_sl REAL, target_method TEXT,

    created_at       TEXT NOT NULL
);
CREATE INDEX idx_decisions_session_ts ON decisions (session_id, ts);
CREATE INDEX idx_decisions_stamp_verdict ON decisions (config_stamp, verdict);

-- --------------------------------------------------------------------------
-- orders
-- --------------------------------------------------------------------------
CREATE TABLE orders (
    order_id         TEXT PRIMARY KEY,
    session_id       TEXT NOT NULL REFERENCES sessions(session_id),
    decision_id      TEXT REFERENCES decisions(decision_id),
    config_stamp     TEXT NOT NULL,

    idempotency_key  TEXT NOT NULL UNIQUE,       -- duplicates refused at the manager
    strategy_tag     TEXT NOT NULL,              -- SEBI algo ID; I10, no default
    broker_order_id  TEXT,

    security_id      TEXT NOT NULL,
    side             TEXT NOT NULL,              -- BUY | SELL
    qty              INTEGER NOT NULL,
    order_type       TEXT NOT NULL,
    price            REAL,
    state            TEXT NOT NULL,

    submitted_at     TEXT NOT NULL,
    acked_at         TEXT,
    latency_ms       REAL,
    request_json     TEXT NOT NULL,
    ack_json         TEXT,
    created_at       TEXT NOT NULL
);
CREATE INDEX idx_orders_session ON orders (session_id, submitted_at);

-- State transitions are appended, never updated in place, so the whole life of
-- an order is reconstructible.
CREATE TABLE order_transitions (
    transition_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id         TEXT NOT NULL REFERENCES orders(order_id),
    config_stamp     TEXT NOT NULL,
    from_state       TEXT,
    to_state         TEXT NOT NULL,
    ts               TEXT NOT NULL,
    detail           TEXT
);
CREATE INDEX idx_order_transitions_order ON order_transitions (order_id, ts);

-- --------------------------------------------------------------------------
-- fills -- BROKER TRUTH. The only source a position may be built from (I6).
-- --------------------------------------------------------------------------
CREATE TABLE fills (
    fill_id          TEXT PRIMARY KEY,
    session_id       TEXT NOT NULL REFERENCES sessions(session_id),
    order_id         TEXT REFERENCES orders(order_id),
    config_stamp     TEXT NOT NULL,
    broker_order_id  TEXT,
    security_id      TEXT NOT NULL,
    strategy_tag     TEXT NOT NULL,
    side             TEXT NOT NULL,
    qty              INTEGER NOT NULL,
    price            REAL NOT NULL,
    ts               TEXT NOT NULL,
    raw_json         TEXT,
    created_at       TEXT NOT NULL
);
CREATE INDEX idx_fills_session_ts ON fills (session_id, ts);

-- --------------------------------------------------------------------------
-- positions -- reconstructed from fills; trail history appended
-- --------------------------------------------------------------------------
CREATE TABLE positions (
    position_row_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id       TEXT NOT NULL REFERENCES sessions(session_id),
    config_stamp     TEXT NOT NULL,
    security_id      TEXT NOT NULL,
    qty              INTEGER NOT NULL,
    avg_price        REAL NOT NULL,
    -- Largest size ever held. The trail's rupee<->price conversion is pinned
    -- to this so booking never moves the stop (IOF_MANUAL.md section 28.3).
    ref_qty          INTEGER NOT NULL,
    realized_pnl     REAL NOT NULL DEFAULT 0.0,
    trail_sl         REAL,
    structural_sl    REAL,
    effective_sl     REAL,
    ts               TEXT NOT NULL,
    reason           TEXT
);
CREATE INDEX idx_positions_session_ts ON positions (session_id, ts);

-- --------------------------------------------------------------------------
-- outcomes -- Gate-1 input, dual basis
--
-- IOF_MANUAL.md section 27. r_close is the Gate-1 primary because it is what
-- the executable system can reproduce; r_touch is the optimistic reference.
-- --------------------------------------------------------------------------
CREATE TABLE outcomes (
    outcome_id       TEXT PRIMARY KEY,
    session_id       TEXT NOT NULL REFERENCES sessions(session_id),
    decision_id      TEXT NOT NULL REFERENCES decisions(decision_id),
    config_stamp     TEXT NOT NULL,
    r_touch          REAL,
    r_close          REAL,
    exit_label       TEXT,                       -- t1 | t2 | t3 | backup_sl | be | time_exit
    -- Target touched AND SL closed through in the same candle: intra-candle
    -- order is unknowable, so it is labelled rather than guessed.
    ambiguous        INTEGER NOT NULL DEFAULT 0,
    -- No candle data -> SKIPPED. Never fabricated.
    skipped          INTEGER NOT NULL DEFAULT 0,
    walked_at        TEXT NOT NULL,
    detail           TEXT
);
CREATE INDEX idx_outcomes_stamp ON outcomes (config_stamp);

-- --------------------------------------------------------------------------
-- audit -- hash-chained, append-only, 5-year retention
--
-- GUARDRAILS.md section 6: SEBI requires 5-year audit retention. Each row
-- includes the previous row's hash, so a tampered or deleted row is
-- detectable rather than merely discouraged.
-- --------------------------------------------------------------------------
CREATE TABLE audit (
    seq              INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id       TEXT,
    config_stamp     TEXT NOT NULL,
    ts               TEXT NOT NULL,
    event_type       TEXT NOT NULL,
    payload          TEXT NOT NULL,              -- JSON
    prev_hash        TEXT NOT NULL,
    row_hash         TEXT NOT NULL
);
CREATE INDEX idx_audit_session ON audit (session_id, seq);

-- --------------------------------------------------------------------------
-- heartbeats / errors -- liveness and failures
-- --------------------------------------------------------------------------
CREATE TABLE heartbeats (
    heartbeat_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id       TEXT REFERENCES sessions(session_id),
    config_stamp     TEXT NOT NULL,
    ts               TEXT NOT NULL,
    feed_age_seconds REAL,
    detail           TEXT
);
CREATE INDEX idx_heartbeats_session_ts ON heartbeats (session_id, ts);

CREATE TABLE errors (
    error_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id       TEXT REFERENCES sessions(session_id),
    config_stamp     TEXT NOT NULL,
    ts               TEXT NOT NULL,
    reason_code      TEXT NOT NULL,              -- core/errors.py; never generic
    message          TEXT NOT NULL,
    context          TEXT
);
CREATE INDEX idx_errors_session_ts ON errors (session_id, ts);

-- --------------------------------------------------------------------------
-- Append-only enforcement.
--
-- GUARDRAILS.md section 2 rule 9. Enforced by trigger, not by review.
-- --------------------------------------------------------------------------
CREATE TRIGGER decisions_no_update BEFORE UPDATE ON decisions
BEGIN SELECT RAISE(ABORT, 'decisions is append-only (GUARDRAILS.md 2.9)'); END;
CREATE TRIGGER decisions_no_delete BEFORE DELETE ON decisions
BEGIN SELECT RAISE(ABORT, 'decisions is append-only (GUARDRAILS.md 2.9)'); END;

CREATE TRIGGER orders_no_delete BEFORE DELETE ON orders
BEGIN SELECT RAISE(ABORT, 'orders is append-only (GUARDRAILS.md 2.9)'); END;

CREATE TRIGGER fills_no_update BEFORE UPDATE ON fills
BEGIN SELECT RAISE(ABORT, 'fills is append-only (GUARDRAILS.md 2.9)'); END;
CREATE TRIGGER fills_no_delete BEFORE DELETE ON fills
BEGIN SELECT RAISE(ABORT, 'fills is append-only (GUARDRAILS.md 2.9)'); END;

CREATE TRIGGER audit_no_update BEFORE UPDATE ON audit
BEGIN SELECT RAISE(ABORT, 'audit is append-only and hash-chained (GUARDRAILS.md 2.9)'); END;
CREATE TRIGGER audit_no_delete BEFORE DELETE ON audit
BEGIN SELECT RAISE(ABORT, 'audit is append-only and hash-chained (GUARDRAILS.md 2.9)'); END;

CREATE TRIGGER snapshots_no_update BEFORE UPDATE ON snapshots
BEGIN SELECT RAISE(ABORT, 'snapshots is the replay substrate; append-only'); END;
CREATE TRIGGER snapshots_no_delete BEFORE DELETE ON snapshots
BEGIN SELECT RAISE(ABORT, 'snapshots is the replay substrate; append-only'); END;
