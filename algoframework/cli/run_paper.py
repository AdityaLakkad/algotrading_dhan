"""`python -m algoframework.cli.run_paper` -- run a strategy against live data.

PLAN.md Phase 5 acceptance: "Full paper session 09:15-15:30, unattended, zero
manual intervention."

Wires the whole framework together:

    preflight -> config -> scrip master -> capability check -> session loop

**It cannot place a real order.** `PaperBroker` reports
`places_real_orders=False`, and `OrderManager` refuses to construct if a broker
that CAN place real orders is handed to a disarmed manager. Arming requires all
three gates and a separate runner (PLAN.md Phase 4).
"""

from __future__ import annotations

import argparse
import sys
import time as wallclock
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from algoframework.core.capability import check
from algoframework.core.clock import RealClock
from algoframework.core.config import load_config
from algoframework.core.contracts import (
    Decision,
    MarketMode,
    Snapshot,
    SourceCapabilities,
)
from algoframework.core.modes import Mode
from algoframework.core.registry import REGISTRY
from algoframework.core.secrets import load_env_file, resolve_secret
from algoframework.data.scripmaster import ScripMaster
from algoframework.data.sources.dhan_rest import DhanRestSource
from algoframework.execution.broker.paper import PaperBroker
from algoframework.execution.ops_limiter import OpsLimiter
from algoframework.execution.order_manager import OrderManager
from algoframework.features.availability import with_derived
from algoframework.features.rolling import RollingMeans
from algoframework.features.standard import build_engine, inputs_for
from algoframework.observability.alerts import Alerter
from algoframework.observability.logging import configure, get_logger
from algoframework.observability.metrics import Metrics
from algoframework.persistence.decision_log import DecisionLog
from algoframework.persistence.execution_log import ExecutionLog
from algoframework.persistence.migrations_runner import connect
from algoframework.risk import capital as cap
from algoframework.risk.overlay import OverlayState
from algoframework.runtime.heartbeat import Heartbeat
from algoframework.runtime.session import ExecutionRecord, Session, SessionSchedule
from algoframework.strategies.base import SessionContext
from algoframework.strategies.example.strategy import build as build_example
from algoframework.strategies.sma_crossover.strategy import build as build_sma_crossover

ROOT = Path(__file__).resolve().parents[2]
NIFTY_SCRIP = 13
log = get_logger("run_paper")


def snapshots_from_rest(
    source: DhanRestSource,
    *,
    underlying: str,
    expiry: date,
    clock: RealClock,
    caps: SourceCapabilities,
    interval_seconds: float,
    max_iterations: int,
) -> Iterator[tuple[Snapshot, OverlayState]]:
    """Poll the chain and yield snapshots.

    Respects the 3s chain throttle by asking it how long to wait rather than
    guessing. The WS feed is the lower-latency path; REST polling is what makes
    an unattended paper session possible without a socket process.
    """
    for _ in range(max_iterations):
        wait = source.chain_throttle.time_until_ready().total_seconds()
        if wait > 0:
            wallclock.sleep(wait + 0.05)

        chain = source.chain(NIFTY_SCRIP, expiry, underlying=underlying)
        now = clock.now()
        age = (now - chain.ts_receive).total_seconds()
        mode = MarketMode.STALE if age > 300 else MarketMode.NORMAL

        yield (
            Snapshot(
                underlying=underlying,
                spot=chain.spot,
                vix=None,
                chain=chain.quotes,
                candles={},
                market_mode=mode,
                ts=now,
                source_caps=SourceCapabilities(
                    name=source.name,
                    granularity=timedelta(seconds=3),
                    fields=dict(caps.fields),
                ),
            ),
            OverlayState(),
        )
        if interval_seconds > 0:
            wallclock.sleep(interval_seconds)


def _parse_params(raw: list[str]) -> dict[str, Any]:
    """`["k=1", "flag=true", "name=x"]` -> `{"k": 1, "flag": True, "name": "x"}`.

    Typed so a strategy reading `ctx.params["base_lots"]` gets an int, not "1".
    Order of attempts: int, float, bool, then the string as-is.
    """
    out: dict[str, Any] = {}
    for item in raw:
        if "=" not in item:
            raise SystemExit(f"--param must be KEY=VALUE, got {item!r}")
        key, value = item.split("=", 1)
        key = key.strip()
        text = value.strip()
        parsed: object
        try:
            parsed = int(text)
        except ValueError:
            try:
                parsed = float(text)
            except ValueError:
                lowered = text.lower()
                parsed = lowered == "true" if lowered in ("true", "false") else text
        out[key] = parsed
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="run_paper", description=__doc__.split("\n")[0])
    parser.add_argument("--strategy", default="example_momentum")
    parser.add_argument("--underlying", default="NIFTY")
    parser.add_argument("--config", type=Path, default=ROOT / "config/framework.yaml")
    parser.add_argument("--db", type=Path, default=ROOT / "state/algoframework.db")
    parser.add_argument(
        "--scripmaster",
        type=Path,
        default=ROOT / "tests/fixtures/scripmaster/dhan_scrip_master_nifty_20260826.csv",
    )
    parser.add_argument("--capital", type=float, default=200_000.0)
    parser.add_argument(
        "--eod-flat",
        default=None,
        help="HH:MM. REQUIRED -- three documents disagree (FINDINGS F-007)",
    )
    parser.add_argument("--iterations", type=int, default=5)
    parser.add_argument("--interval", type=float, default=3.0)
    parser.add_argument(
        "--no-persist",
        action="store_true",
        help="run without touching any database: no migrations, no cards written. "
        "The session still logs to stdout and prints its summary.",
    )
    parser.add_argument(
        "--param",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="strategy parameter, repeatable. VALUE is parsed as int, float, "
        "bool (true/false) or string. Hashed into nothing here -- params reach "
        "the strategy via SessionContext.",
    )
    args = parser.parse_args(argv)

    params = _parse_params(args.param)

    configure()

    if args.eod_flat is None:
        print(
            "--eod-flat is required. The EOD flatten time is contradicted across "
            "three documents (15:15 / 15:25 / 15:35) -- see docs/FINDINGS.md F-007. "
            "The session will not start on a guess.",
            file=sys.stderr,
        )
        return 2
    hh, mm = (int(p) for p in args.eod_flat.split(":"))

    clock = RealClock()
    loaded = load_config(args.config)
    conn = None if args.no_persist else connect(args.db)
    if conn is None:
        log.info("persistence disabled", reason="--no-persist")

    env = load_env_file(ROOT / ".dhan_env", required=False)
    client = resolve_secret("DHAN_CLIENT_ID", env_file=env)
    token = resolve_secret("DHAN_ACCESS_TOKEN", env_file=env)
    assert client is not None and token is not None

    scrip = ScripMaster.from_csv(args.scripmaster)
    lot_size = scrip.lot_size(args.underlying)
    source = DhanRestSource(client.reveal(), token.reveal(), clock=clock)
    expiry = source.expiries(NIFTY_SCRIP)[0]

    REGISTRY.register("example_momentum", build_example)
    REGISTRY.register("sma_crossover", build_sma_crossover)
    strategy = REGISTRY.create(args.strategy)

    # Raw source fields -> derived features the framework can compute.
    # Without this the gate refuses every strategy that thinks in derived
    # terms, however healthy the feed. See features/availability.py.
    caps = with_derived(source.capabilities())
    plan = check(strategy, caps, Mode.PAPER)  # type: ignore[arg-type]
    log.info("capability check", outcome=plan.outcome.value, degraded=list(plan.degraded_inputs))
    if not plan.may_run:
        print("capability check REFUSED:\n" + plan.describe(), file=sys.stderr)
        return 1

    broker = PaperBroker(clock=clock)
    risk = cap.resolve(args.capital, loaded.config.risk)
    manager = OrderManager(
        broker,
        clock=clock,
        limiter=OpsLimiter(clock=clock, **loaded.config.execution.ops.model_dump()),
        risk=risk,
    )
    engine = build_engine()
    strike_step = scrip.strike_step(args.underlying, expiry)
    # Trailing spot means for sma_crossover. Accumulated from `spot` on every
    # polled snapshot -- see features/rolling.py. Harmless for other strategies:
    # the sma_* features simply stay unavailable and unread.
    rolling = RollingMeans(
        fast_seconds=float(params.get("sma_fast_seconds", 14.0)),
        slow_seconds=float(params.get("sma_slow_seconds", 20.0)),
    )
    # Yesterday's close, for spot_move_pct. From the charts endpoint, ending
    # YESTERDAY -- including today would be look-ahead (the strategy spec).
    daily = source.candles(
        str(scrip.index(args.underlying).security_id),
        segment="IDX_I",
        instrument="INDEX",
        interval="25",
        start=clock.today() - timedelta(days=6),
        end=clock.today(),
    )
    prior = [c for c in daily if c.ts_open.date() < clock.today()]
    y_close = prior[-1].close if prior else None
    log.info("session inputs", strike_step=strike_step, y_close=y_close)

    decisions = None if conn is None else DecisionLog(conn)
    execlog = None if conn is None else ExecutionLog(conn)
    alerter = Alerter()
    session_ids: dict[str, int] = {"n": 0}

    def _sink(s: Snapshot, d: Decision) -> None:
        if decisions is not None and conn is not None:
            _persist(decisions, conn, session, s, d, session_ids)

    def _exec_sink(record: ExecutionRecord) -> None:
        if execlog is None or conn is None:
            return
        # The card that triggered this order was persisted moments ago in _sink,
        # so its id is the current counter value.
        decision_id = f"{session.session_id}-D{session_ids['n']:05d}"
        order_id = f"{session.session_id}-O-{record.request.idempotency_key}"
        execlog.persist_order(
            record.tracked,
            order_id=order_id,
            session_id=session.session_id,
            decision_id=decision_id,
            config_stamp=loaded.stamp,
            ack_raw=dict(record.ack.raw),
        )
        for fill in record.new_fills:
            execlog.persist_fill(
                fill, session_id=session.session_id, order_id=order_id, config_stamp=loaded.stamp
            )
        if record.position is not None:
            last_ts = record.new_fills[-1].ts if record.new_fills else clock.now()
            execlog.persist_position(
                record.position,
                session_id=session.session_id,
                config_stamp=loaded.stamp,
                ts=last_ts,
                reason="fill",
            )

    session = Session(
        strategy=strategy,  # type: ignore[arg-type]
        clock=clock,
        order_manager=manager,
        schedule=SessionSchedule(eod_flat_at=__import__("datetime").time(hh, mm)),
        context=SessionContext(
            trade_date=clock.today(),
            underlying=args.underlying,
            config_stamp=loaded.stamp,
            lot_size=lot_size,
            session_capital=args.capital,
            params=params,
        ),
        run_plan=plan,
        card_sink=_sink,
        execution_sink=_exec_sink,
        heartbeat=Heartbeat(clock=clock, alerter=alerter),
        alerter=alerter,
        metrics=Metrics(),
        features=lambda snap: engine.compute(
            inputs_for(
                snap,
                y_close=y_close,
                strike_step=strike_step,
                sma_fast=rolling.last_fast,
                sma_slow=rolling.last_slow,
                sma_signal=rolling.last_signal,
            )
        ),
    )

    if conn is not None:
        conn.execute(
            "INSERT INTO sessions (session_id, trade_date, underlying, config_stamp, mode,"
            " armed, capital_at_open, capability_plan, started_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (
                session.session_id,
                clock.today().isoformat(),
                args.underlying,
                loaded.stamp,
                "paper",
                0,
                args.capital,
                plan.describe(),
                clock.now().isoformat(),
            ),
        )

    log.info(
        "session start",
        session_id=session.session_id,
        strategy=args.strategy,
        lot_size=lot_size,
        expiry=expiry.isoformat(),
        stamp=loaded.stamp,
    )

    for snap, overlay in snapshots_from_rest(
        source,
        underlying=args.underlying,
        expiry=expiry,
        clock=clock,
        caps=caps,
        interval_seconds=args.interval,
        max_iterations=args.iterations,
    ):
        # Feed the paper broker the REAL price so fills are simulated against
        # the market that actually existed.
        for (_strike, _opt), quote in snap.chain.items():
            broker.set_reference_price(quote.security_id, quote.ltp)
        # Update the trailing spot means BEFORE the strategy sees the snapshot.
        rolling.observe(snap.ts, snap.spot)
        session.step(snap, overlay)
        if session.should_stop(clock.now()):
            break

    if conn is not None:
        conn.execute(
            "UPDATE sessions SET ended_at = ? WHERE session_id = ?",
            (clock.now().isoformat(), session.session_id),
        )

    summary = session.summary()
    log.info("session end", **{k: v for k, v in summary.items() if k != "metrics"})
    print("\nSESSION SUMMARY")
    for key in (
        "session_id",
        "strategy",
        "config_stamp",
        "capability",
        "iterations",
        "cards_persisted",
        "verdicts",
        "orders_placed",
        "orders_refused",
        "fills_recorded",
        "kill_file_trips",
    ):
        print(f"  {key:<18} {summary[key]}")
    if decisions is not None and execlog is not None:
        print(f"  cards in DB        {decisions.count(session.session_id)}")
        print(f"  verdicts in DB     {decisions.verdict_counts(session.session_id)}")
        print(f"  orders in DB       {execlog.order_count(session.session_id)}")
        print(f"  fills in DB        {execlog.fill_count(session.session_id)}")
        print(f"  position rows      {execlog.position_rows(session.session_id)}")
    else:
        print("  cards in DB        (persistence disabled: --no-persist)")
    return 0


def _persist(
    decisions: DecisionLog,
    conn: object,
    session: Session,
    snap: Snapshot,
    decision: Decision,
    counter: dict[str, int],
) -> None:
    """I7: every card, every iteration, before the order path."""
    counter["n"] += 1
    snapshot_id = f"{session.session_id}-S{counter['n']:05d}"
    decisions.persist_snapshot(
        snap,
        snapshot_id=snapshot_id,
        session_id=session.session_id,
        config_stamp=decision.config_stamp,
    )
    decisions.persist_decision(
        decision,
        decision_id=f"{session.session_id}-D{counter['n']:05d}",
        session_id=session.session_id,
        snapshot_id=snapshot_id,
        ts=snap.ts,
    )


if __name__ == "__main__":
    raise SystemExit(main())
