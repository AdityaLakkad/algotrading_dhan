"""The session orchestrator. Preflight -> baselines -> scan loop -> EOD flat.

ARCHITECTURE.md section 5.1. This is the thing that runs.

Three properties it exists to guarantee, each of which was a defect in the
previous build:

**I7 — a card is persisted on EVERY iteration**, before the order path is even
considered, and regardless of every lock. "A locked session is still generating
evidence. Losing that evidence is losing the only thing that eventually answers
whether the edge is real."

**Kill file checked EVERY iteration** (GUARDRAILS.md section 4), not once at
startup. Defect A5's sibling: a control read once is a control that stops
working the moment it matters.

**market_mode gates the order path** (defect A3). No order exists without a
snapshot, no snapshot exists without a market mode, and a non-NORMAL mode makes
the card non-live-eligible rather than skipping the scan.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, time

from algoframework.core.capability import Outcome, RunPlan
from algoframework.core.clock import Clock
from algoframework.core.contracts import (
    Decision,
    Fill,
    MarketMode,
    OrderAck,
    OrderRequest,
    Position,
    Snapshot,
    Verdict,
)
from algoframework.core.errors import AlgoFrameworkError
from algoframework.execution.order_manager import OrderManager, OrderRefused, TrackedOrder
from algoframework.execution.position_manager import PositionManager
from algoframework.features.base import FeatureFrame
from algoframework.observability.alerts import Alerter, Severity
from algoframework.observability.logging import get_logger
from algoframework.observability.metrics import Metrics
from algoframework.risk.overlay import OverlayState, kill_file_present
from algoframework.runtime.heartbeat import Heartbeat
from algoframework.strategies.base import SessionContext, Strategy, StrategyState

log = get_logger("session")

#: the strategy spec market gate window.
MARKET_OPEN = time(9, 15)
MARKET_SCAN_CLOSE = time(15, 35)


@dataclass(frozen=True, slots=True)
class SessionSchedule:
    """When the session does what.

    **`eod_flat_at` has NO default.** Three documents disagree -- 15:15
    (GUARDRAILS.md section 4, the strategy spec), 15:25
    (the strategy spec, PLAN.md Phase 4) and a market gate that scans
    to 15:35. That is docs/FINDINGS.md **F-007**, and it is the operator's to
    resolve. Requiring it here means a session cannot start on a guess.
    """

    eod_flat_at: time
    engine_stop_at: time = time(15, 30)

    def __post_init__(self) -> None:
        if self.eod_flat_at >= self.engine_stop_at:
            raise ValueError(
                f"eod_flat_at ({self.eod_flat_at}) must precede engine_stop_at "
                f"({self.engine_stop_at}); there must be time to flatten"
            )


@dataclass
class SessionStats:
    iterations: int = 0
    cards_persisted: int = 0
    orders_placed: int = 0
    orders_refused: int = 0
    fills_recorded: int = 0
    kill_file_trips: int = 0
    stale_snapshots: int = 0
    verdicts: dict[str, int] = field(default_factory=dict)

    def record_verdict(self, verdict: str) -> None:
        if verdict not in self.verdicts:
            self.verdicts[verdict] = 0
        self.verdicts[verdict] += 1


#: Persists a card. Injected so the loop is testable without a database.
CardSink = Callable[[Snapshot, Decision], None]

#: Computes features for one snapshot. Injected for the same reason.
FeatureComputer = Callable[[Snapshot], FeatureFrame]


@dataclass(frozen=True, slots=True)
class ExecutionRecord:
    """One order and everything that came back from it.

    Handed to `execution_sink` after a successful `place()` so the runner can
    persist the `orders` / `fills` / `positions` trail. The `Session` itself
    never writes -- it threads `new_fills` into `strategy.on_fill` and passes
    this on. `position` is broker truth, rebuilt from every fill for the
    instrument so far (I6), and is `None` only if those fills net to flat.
    """

    decision: Decision
    tracked: TrackedOrder
    ack: OrderAck
    request: OrderRequest
    new_fills: tuple[Fill, ...]
    position: Position | None


#: Persists an execution record. Injected; defaults to a no-op.
ExecutionSink = Callable[[ExecutionRecord], None]


class Session:
    """One trading session for one strategy on one underlying."""

    def __init__(
        self,
        *,
        strategy: Strategy,
        clock: Clock,
        order_manager: OrderManager,
        schedule: SessionSchedule,
        context: SessionContext,
        run_plan: RunPlan,
        card_sink: CardSink,
        heartbeat: Heartbeat,
        alerter: Alerter,
        metrics: Metrics | None = None,
        features: FeatureComputer | None = None,
        execution_sink: ExecutionSink | None = None,
    ) -> None:
        if run_plan.outcome is Outcome.REFUSE:
            raise AlgoFrameworkError(
                "capability check refused; the session must not start:\n" + run_plan.describe(),
                reason="session_capability_refused",
            )
        self._strategy = strategy
        self._clock = clock
        self._orders = order_manager
        self._schedule = schedule
        self._context = context
        self._run_plan = run_plan
        self._sink = card_sink
        self._heartbeat = heartbeat
        self._alerter = alerter
        self._metrics = metrics or Metrics()
        # Injected so the loop is testable without a feature engine, and so the
        # runner decides which features exist rather than the session.
        self._compute_features = features or (lambda _snap: FeatureFrame(values={}, unavailable={}))
        self._execution_sink: ExecutionSink = execution_sink or (lambda _record: None)
        self._state: StrategyState = strategy.on_session_start(context)
        #: Fills seen and already handed to `on_fill`. Broker fills are
        #: cumulative, so this is what makes a fill processed exactly once.
        self._seen_fills: set[str] = set()
        #: Lower bound for `fills_since`. Set at construction so a fill that
        #: lands before the first `step()` is still caught.
        self._started_at = clock.now()
        self.stats = SessionStats()
        self.session_id = f"{context.underlying}-{context.trade_date:%Y%m%d}-{uuid.uuid4().hex[:8]}"

    # -- the loop ------------------------------------------------------

    def step(self, snap: Snapshot, overlay_state: OverlayState) -> Decision:
        """One iteration. Persists a card unconditionally, then may order.

        Order of operations is the point:
          1. heartbeat + kill file        -- checked EVERY iteration
          2. evaluate                     -- pure, always runs
          3. PERSIST THE CARD             -- always, before any order logic
          4. order path                   -- only if everything permits
        """
        self.stats.iterations += 1
        started = self._clock.now()

        # 1. Liveness and the kill file. Both every iteration, both before
        #    anything can place an order.
        self._heartbeat.check()
        killed = kill_file_present()
        if killed:
            self.stats.kill_file_trips += 1

        if snap.market_mode is MarketMode.STALE:
            self.stats.stale_snapshots += 1

        # 2. Evaluate. Pure, and runs under every lock state.
        decision = self._strategy.evaluate(snap, self._compute_features(snap), self._state)
        self._metrics.observe(
            "tick_to_decision_ms", (self._clock.now() - started).total_seconds() * 1000
        )

        # 3. Persist. I7 -- unconditional, before the order path.
        self._sink(snap, decision)
        self.stats.cards_persisted += 1
        self.stats.record_verdict(decision.verdict.value)

        # 4. The order path. Every gate below only BLOCKS; none of them can
        #    prevent the card above from existing.
        if not self._may_order(snap, decision, killed=killed):
            return decision

        self._try_place(decision, overlay_state)
        return decision

    def _may_order(self, snap: Snapshot, decision: Decision, *, killed: bool) -> bool:
        """Every reason an ENTER card does not become an order."""
        if decision.verdict is not Verdict.ENTER:
            return False
        if not decision.live_eligible:
            # The strategy said "ENTER, but not with real money".
            return False
        if decision.instrument is None or decision.size_lots <= 0:
            return False
        if killed:
            log.warning("order suppressed: kill file present", reason="kill_file")
            return False
        if snap.market_mode is not MarketMode.NORMAL:
            # Defect A3: the market mode gates the ORDER, not the scan.
            log.warning(
                "order suppressed: market mode",
                reason="market_mode_not_normal",
                market_mode=snap.market_mode.value,
            )
            return False
        return True

    def _try_place(self, decision: Decision, overlay_state: OverlayState) -> None:
        from algoframework.core.contracts import OrderRequest
        from algoframework.execution.order_manager import idempotency_key

        assert decision.instrument is not None
        key = idempotency_key(
            strategy_tag=self._strategy.name,
            security_id=decision.instrument.security_id,
            side="BUY",
            qty=decision.size_lots * self._context.lot_size,
            trade_date=self._context.trade_date.isoformat(),
            sequence=self.stats.orders_placed + 1,
        )
        request = OrderRequest(
            instrument=decision.instrument,
            side="BUY",
            qty=decision.size_lots * self._context.lot_size,
            order_type="MARKET",
            price=None,
            idempotency_key=key,
            strategy_tag=self._strategy.name,
        )
        began = self._clock.now()
        try:
            ack = self._orders.place(request, overlay_state)
        except OrderRefused as exc:
            # A refusal is expected and is evidence, not a crash.
            self.stats.orders_refused += 1
            self._metrics.increment(f"refused.{exc.reason}")
            log.warning("order refused", reason=exc.reason, detail=exc.message)
            return
        self.stats.orders_placed += 1
        self._metrics.observe(
            "decision_to_ack_ms", (self._clock.now() - began).total_seconds() * 1000
        )
        self._process_fills(decision, request, ack)

    def _process_fills(self, decision: Decision, request: OrderRequest, ack: OrderAck) -> None:
        """Thread new broker fills into `on_fill`, then hand the record on.

        GUARDRAILS.md I6: position comes from fills, never from the decision.
        The strategy's state advances ONLY here -- `evaluate()` is pure and
        cannot -- which is what makes an `on_fill` "already entered" guard real
        rather than inert (docs/FINDINGS.md F-104).
        """
        all_fills = self._orders.fills_since(self._started_at)
        fresh = tuple(f for f in all_fills if f.fill_id not in self._seen_fills)
        if not fresh:
            return

        security_id = request.instrument.security_id
        instrument_fills = tuple(f for f in all_fills if f.instrument.security_id == security_id)
        position = PositionManager.from_fills(instrument_fills)

        for fill in fresh:
            self._seen_fills.add(fill.fill_id)
            self.stats.fills_recorded += 1
            self._state = self._strategy.on_fill(fill, position, self._state)  # type: ignore[arg-type]
            log.info(
                "fill",
                fill_id=fill.fill_id,
                security_id=fill.instrument.security_id,
                side=fill.side,
                qty=fill.qty,
                price=fill.price,
                position_qty=None if position is None else position.qty,
            )

        tracked = self._orders.get(request.idempotency_key)
        self._execution_sink(
            ExecutionRecord(
                decision=decision,
                tracked=tracked,
                ack=ack,
                request=request,
                new_fills=fresh,
                position=position,
            )
        )

    # -- schedule ------------------------------------------------------

    def should_flatten(self, now: datetime) -> bool:
        """EOD flat. F-007 -- the time comes from the schedule, never a default."""
        return now.time() >= self._schedule.eod_flat_at

    def should_stop(self, now: datetime) -> bool:
        return now.time() >= self._schedule.engine_stop_at

    def market_window(self, now: datetime) -> MarketMode:
        """The market gate, from wall-clock alone. the strategy spec."""
        if now.weekday() >= 5:
            return MarketMode.CLOSED
        if not (MARKET_OPEN <= now.time() <= MARKET_SCAN_CLOSE):
            return MarketMode.OFF_HOURS
        return MarketMode.NORMAL

    def run(self, snapshots: Iterator[tuple[Snapshot, OverlayState]]) -> SessionStats:
        """Drive the loop to EOD. Snapshots are supplied by the runner."""
        for snap, overlay_state in snapshots:
            now = self._clock.now()
            if self.should_stop(now):
                log.info("engine stop", reason="eod", at=now.isoformat())
                break
            if self.should_flatten(now):
                self._alerter.raise_alert(
                    Severity.INFO,
                    "eod_flat",
                    "EOD flatten window reached",
                    ts=now,
                )
            self.step(snap, overlay_state)
        return self.stats

    def summary(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "strategy": self._strategy.name,
            "version": self._strategy.version,
            "config_stamp": self._context.config_stamp,
            "capability": self._run_plan.outcome.value,
            "degraded_inputs": list(self._run_plan.degraded_inputs),
            "iterations": self.stats.iterations,
            "cards_persisted": self.stats.cards_persisted,
            "verdicts": dict(self.stats.verdicts),
            "orders_placed": self.stats.orders_placed,
            "orders_refused": self.stats.orders_refused,
            "fills_recorded": self.stats.fills_recorded,
            "kill_file_trips": self.stats.kill_file_trips,
            "metrics": self._metrics.snapshot(),
        }
