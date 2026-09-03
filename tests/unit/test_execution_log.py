"""ExecutionLog: the orders / fills / positions trail. docs/FINDINGS.md F-106."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

from algoframework.core.clock import SimClock, ist_at
from algoframework.core.config import RiskConfig
from algoframework.core.contracts import Instrument, OrderRequest
from algoframework.execution.broker.paper import PaperBroker
from algoframework.execution.ops_limiter import OpsLimiter
from algoframework.execution.order_manager import OrderManager, idempotency_key
from algoframework.execution.position_manager import PositionManager
from algoframework.persistence.execution_log import ExecutionLog
from algoframework.persistence.migrations_runner import connect
from algoframework.risk import capital as cap
from algoframework.risk.overlay import OverlayState

T0 = ist_at(2026, 8, 31, 10, 15)
INST = Instrument(
    security_id="46991",
    symbol="NIFTY-24150-CE",
    underlying="NIFTY",
    exchange_segment="NSE_FNO",
    instrument_type="OPTIDX",
    lot_size=65,
    tick_size=0.05,
    strike=24150.0,
    option_type="CE",
)
RISK_CFG = RiskConfig(
    per_trade_pct=2.5,
    soft_lock_pct=5.0,
    hard_flat_pct=12.5,
    profit_circuit_pct=30.0,
    net_cost_floor_rupees=750,
    slippage_halt_bps=60,
    max_lots=4,
    live_max_lots=2,
)


def _db(tmp_path: Path):  # type: ignore[no-untyped-def]
    conn = connect(tmp_path / "t.db")
    conn.execute(
        "INSERT INTO sessions (session_id, trade_date, underlying, config_stamp, mode,"
        " armed, capital_at_open, capability_plan, started_at)"
        " VALUES ('S1','2026-08-31','NIFTY','stamp01','paper',0,200000.0,'plan','2026-08-31T09:15:00')"
    )
    return conn


def _place_one(clock: SimClock):  # type: ignore[no-untyped-def]
    broker = PaperBroker(clock=clock)
    broker.set_reference_price(INST.security_id, 140.0)
    risk = cap.resolve(200_000.0, RISK_CFG)
    manager = OrderManager(broker, clock=clock, limiter=OpsLimiter(clock=clock), risk=risk)
    key = idempotency_key(
        strategy_tag="t",
        security_id=INST.security_id,
        side="BUY",
        qty=65,
        trade_date="2026-08-31",
        sequence=1,
    )
    req = OrderRequest(
        instrument=INST,
        side="BUY",
        qty=65,
        order_type="MARKET",
        price=None,
        idempotency_key=key,
        strategy_tag="t",
    )
    ack = manager.place(req, OverlayState())
    return manager, key, ack


def test_order_fill_and_position_round_trip(tmp_path: Path) -> None:
    conn = _db(tmp_path)
    log = ExecutionLog(conn)
    clock = SimClock(T0)
    manager, key, ack = _place_one(clock)

    tracked = manager.get(key)
    fills = manager.fills_since(T0)
    position = PositionManager.from_fills(fills)
    assert position is not None

    log.persist_order(
        tracked,
        order_id="S1-O-1",
        session_id="S1",
        decision_id=None,
        config_stamp="stamp01",
        ack_raw=dict(ack.raw),
    )
    for f in fills:
        log.persist_fill(f, session_id="S1", order_id="S1-O-1", config_stamp="stamp01")
    log.persist_position(
        position, session_id="S1", config_stamp="stamp01", ts=fills[-1].ts, reason="fill"
    )

    assert log.order_count("S1") == 1
    assert log.fill_count("S1") == 1
    assert log.position_rows("S1") == 1

    order_row = conn.execute(
        "SELECT state, side, qty, broker_order_id, request_json FROM orders WHERE order_id='S1-O-1'"
    ).fetchone()
    assert order_row[0] == "filled"
    assert order_row[1] == "BUY"
    assert order_row[2] == 65
    assert order_row[3] == tracked.broker_order_id
    assert json.loads(order_row[4])["idempotency_key"] == key

    trans = conn.execute(
        "SELECT to_state, detail FROM order_transitions WHERE order_id='S1-O-1'"
    ).fetchall()
    assert ("filled", "broker ack") in [(t[0], t[1]) for t in trans]

    pos_row = conn.execute(
        "SELECT qty, avg_price, ref_qty, reason FROM positions WHERE session_id='S1'"
    ).fetchone()
    assert pos_row[0] == 65
    assert pos_row[2] == 65
    assert pos_row[3] == "fill"


def test_persist_order_is_idempotent_on_repeat_sightings(tmp_path: Path) -> None:
    """A later fill on the same order re-presents it; the row and its
    transitions must not duplicate."""
    conn = _db(tmp_path)
    log = ExecutionLog(conn)
    manager, key, _ = _place_one(SimClock(T0))
    tracked = manager.get(key)

    for _ in range(3):
        log.persist_order(
            tracked, order_id="S1-O-1", session_id="S1", decision_id=None, config_stamp="stamp01"
        )

    assert log.order_count("S1") == 1
    trans = conn.execute(
        "SELECT COUNT(*) FROM order_transitions WHERE order_id='S1-O-1'"
    ).fetchone()[0]
    assert trans == len(tracked.transitions), "transitions were written more than once"


def test_persist_fill_is_idempotent(tmp_path: Path) -> None:
    conn = _db(tmp_path)
    log = ExecutionLog(conn)
    manager, key, _ = _place_one(SimClock(T0))
    log.persist_order(
        manager.get(key), order_id="S1-O-1", session_id="S1", decision_id=None, config_stamp="s"
    )
    fill = manager.fills_since(T0)[0]
    log.persist_fill(fill, session_id="S1", order_id="S1-O-1", config_stamp="s")
    log.persist_fill(fill, session_id="S1", order_id="S1-O-1", config_stamp="s")
    assert log.fill_count("S1") == 1


def test_positions_append_a_new_row_per_change(tmp_path: Path) -> None:
    """A position is history, not a mutable cell -- each change is a new row."""
    conn = _db(tmp_path)
    log = ExecutionLog(conn)
    manager, _key, _ = _place_one(SimClock(T0))
    position = PositionManager.from_fills(manager.fills_since(T0))
    assert position is not None

    log.persist_position(position, session_id="S1", config_stamp="s", ts=T0, reason="fill")
    log.persist_position(
        position, session_id="S1", config_stamp="s", ts=T0 + timedelta(minutes=5), reason="mark"
    )
    assert log.position_rows("S1") == 2
    reasons = [
        r[0]
        for r in conn.execute(
            "SELECT reason FROM positions WHERE session_id='S1' ORDER BY ts"
        ).fetchall()
    ]
    assert reasons == ["fill", "mark"]


def test_a_session_with_no_orders_reads_back_zero(tmp_path: Path) -> None:
    conn = _db(tmp_path)
    log = ExecutionLog(conn)
    assert log.order_count("S1") == 0
    assert log.fill_count("S1") == 0
    assert log.position_rows("S1") == 0


def test_session_execution_sink_persists_the_trail_end_to_end(tmp_path: Path) -> None:
    """F-104 + F-106 together: a Session places a paper order, threads the fill
    into on_fill, and the execution_sink writes orders / fills / positions --
    the exact shape cli/run_paper wires."""
    from datetime import date, time

    from algoframework.core.capability import Outcome, RunPlan
    from algoframework.core.contracts import (
        Decision,
        MarketMode,
        Side,
        Snapshot,
        SourceCapabilities,
        Verdict,
    )
    from algoframework.core.modes import Mode
    from algoframework.observability.alerts import Alerter
    from algoframework.runtime.heartbeat import Heartbeat
    from algoframework.runtime.session import ExecutionRecord, Session, SessionSchedule
    from algoframework.strategies.base import SessionContext, StrategyBase

    conn = _db(tmp_path)
    execlog = ExecutionLog(conn)
    clock = SimClock(T0)
    broker = PaperBroker(clock=clock)
    broker.set_reference_price(INST.security_id, 140.0)
    risk = cap.resolve(200_000.0, RISK_CFG)
    manager = OrderManager(broker, clock=clock, limiter=OpsLimiter(clock=clock), risk=risk)

    class EnterOnce(StrategyBase):
        name, version = "e2e", "1.0.0"

        def cleared_modes(self):  # type: ignore[no-untyped-def]
            return frozenset({Mode.PAPER})

        def evaluate(self, snap, feats, state):  # type: ignore[no-untyped-def]
            if state.data.get("done"):
                return Decision(Verdict.SKIP, None, None, 0, None, (), {}, "stamp01")
            return Decision(
                Verdict.ENTER,
                Side.CE,
                INST,
                1,
                None,
                (),
                {"w": "e2e"},
                "stamp01",
                live_eligible=True,
            )

        def on_fill(self, fill, pos, state):  # type: ignore[no-untyped-def]
            return state.with_(done=True)

    def _exec_sink(record: ExecutionRecord) -> None:
        oid = f"S1-O-{record.request.idempotency_key}"
        execlog.persist_order(
            record.tracked, order_id=oid, session_id="S1", decision_id=None, config_stamp="stamp01"
        )
        for f in record.new_fills:
            execlog.persist_fill(f, session_id="S1", order_id=oid, config_stamp="stamp01")
        if record.position is not None:
            execlog.persist_position(
                record.position,
                session_id="S1",
                config_stamp="stamp01",
                ts=record.new_fills[-1].ts,
                reason="fill",
            )

    session = Session(
        strategy=EnterOnce(),
        clock=clock,
        order_manager=manager,
        schedule=SessionSchedule(eod_flat_at=time(15, 15)),
        context=SessionContext(
            trade_date=date(2026, 8, 31),
            underlying="NIFTY",
            config_stamp="stamp01",
            lot_size=65,
            session_capital=200_000.0,
        ),
        run_plan=RunPlan(outcome=Outcome.RUN, strategy="e2e", mode=Mode.PAPER, source="t"),
        card_sink=lambda s, d: None,
        execution_sink=_exec_sink,
        heartbeat=Heartbeat(clock=clock, alerter=Alerter(sinks=())),
        alerter=Alerter(sinks=()),
    )

    snap = Snapshot(
        underlying="NIFTY",
        spot=24150.0,
        vix=14.0,
        chain={},
        candles={},
        market_mode=MarketMode.NORMAL,
        ts=T0,
        source_caps=SourceCapabilities(name="t", granularity=None, fields={}),
    )
    session.step(snap, OverlayState())

    assert session.stats.fills_recorded == 1
    assert execlog.order_count("S1") == 1
    assert execlog.fill_count("S1") == 1
    assert execlog.position_rows("S1") == 1
    row = conn.execute("SELECT qty, side, state FROM orders WHERE session_id='S1'").fetchone()
    assert row == (65, "BUY", "filled")
