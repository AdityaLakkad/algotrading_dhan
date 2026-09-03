"""The session loop. PLAN.md Phase 4/5 acceptance."""

from __future__ import annotations

from datetime import date, time, timedelta
from pathlib import Path

import pytest

from algoframework.core.capability import Outcome, RunPlan
from algoframework.core.clock import SimClock, ist_at
from algoframework.core.config import RiskConfig
from algoframework.core.contracts import (
    Decision,
    Instrument,
    MarketMode,
    Side,
    Snapshot,
    SourceCapabilities,
    Verdict,
)
from algoframework.core.errors import AlgoFrameworkError
from algoframework.core.modes import Mode
from algoframework.execution.broker.paper import PaperBroker
from algoframework.execution.ops_limiter import OpsLimiter
from algoframework.execution.order_manager import OrderManager
from algoframework.observability.alerts import Alerter, Severity
from algoframework.risk import capital as cap
from algoframework.risk.overlay import OverlayState
from algoframework.runtime.heartbeat import Heartbeat
from algoframework.runtime.session import ExecutionRecord, Session, SessionSchedule
from algoframework.strategies.base import SessionContext, StrategyBase, StrategyState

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


class AlwaysEnter(StrategyBase):
    """A strategy that always wants to trade. Isolates the framework's gates."""

    name, version = "always_enter", "1.0.0"

    def cleared_modes(self) -> frozenset[Mode]:
        return frozenset({Mode.PAPER})

    def evaluate(self, snap, feats, state) -> Decision:  # type: ignore[no-untyped-def]
        return Decision(
            verdict=Verdict.ENTER,
            side=Side.CE,
            instrument=INST,
            size_lots=1,
            exit_plan=None,
            degraded_inputs=(),
            reasoning={"why": "test"},
            config_stamp="e912ba6a",
            live_eligible=True,
        )


def snapshot(mode: MarketMode = MarketMode.NORMAL, ts=T0) -> Snapshot:  # type: ignore[no-untyped-def]
    return Snapshot(
        underlying="NIFTY",
        spot=24150.0,
        vix=14.0,
        chain={},
        candles={},
        market_mode=mode,
        ts=ts,
        source_caps=SourceCapabilities(name="t", granularity=None, fields={}),
    )


def build(tmp_path: Path, clock: SimClock, *, strategy=None, records=None):  # type: ignore[no-untyped-def]
    broker = PaperBroker(clock=clock)
    broker.set_reference_price(INST.security_id, 140.0)
    risk = cap.resolve(200_000.0, RISK_CFG)
    manager = OrderManager(broker, clock=clock, limiter=OpsLimiter(clock=clock), risk=risk)
    cards: list[tuple[Snapshot, Decision]] = []
    alerter = Alerter(sinks=())
    session = Session(
        strategy=strategy or AlwaysEnter(),
        clock=clock,
        order_manager=manager,
        schedule=SessionSchedule(eod_flat_at=time(15, 15)),
        context=SessionContext(
            trade_date=date(2026, 8, 31),
            underlying="NIFTY",
            config_stamp="e912ba6a",
            lot_size=65,
            session_capital=200_000.0,
        ),
        run_plan=RunPlan(
            outcome=Outcome.RUN, strategy="always_enter", mode=Mode.PAPER, source="test"
        ),
        card_sink=lambda s, d: cards.append((s, d)),
        execution_sink=(records.append if records is not None else None),
        heartbeat=Heartbeat(clock=clock, alerter=alerter),
        alerter=alerter,
    )
    return session, cards, broker, alerter


# --- ACCEPTANCE: I7 -- cards persist under EVERY lock state ---------------


def test_a_card_is_persisted_even_under_the_kill_file(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """GUARDRAILS.md I7 / PLAN.md Phase 4: "with state/KILL present, a scan
    still produces and persists a full card"."""
    import algoframework.runtime.session as session_mod

    clock = SimClock(T0)
    session, cards, broker, _ = build(tmp_path, clock)
    monkeypatch.setattr(session_mod, "kill_file_present", lambda: True)

    decision = session.step(snapshot(), OverlayState())

    assert decision.verdict is Verdict.ENTER, "scanning must continue under a lock"
    assert len(cards) == 1, "the card was not persisted"
    assert broker.fills(T0) == (), "an order was placed under the kill file"
    assert session.stats.kill_file_trips == 1


def test_the_kill_file_is_checked_every_iteration(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """GUARDRAILS.md section 4: "checked every loop iteration, not once at startup".

    The file appears mid-session. If it were read once, the second order would
    still go through.
    """
    import algoframework.runtime.session as session_mod

    clock = SimClock(T0)
    session, cards, broker, _ = build(tmp_path, clock)

    present = False
    monkeypatch.setattr(session_mod, "kill_file_present", lambda: present)

    session.step(snapshot(), OverlayState())
    assert len(broker.fills(T0)) == 1, "the first order should have gone through"

    present = True  # operator drops the kill file mid-session
    clock.advance(timedelta(seconds=1))
    session.step(snapshot(), OverlayState())

    assert len(broker.fills(T0)) == 1, "an order was placed AFTER the kill file appeared"
    assert len(cards) == 2, "scanning must continue"


def test_cards_persist_under_a_hard_lock(tmp_path: Path) -> None:
    """A locked session is still generating evidence."""
    clock = SimClock(T0)
    session, cards, broker, _ = build(tmp_path, clock)
    session.step(snapshot(), OverlayState(soft_locked=True))
    assert len(cards) == 1
    assert broker.fills(T0) == ()
    assert session.stats.orders_refused == 1


# --- ACCEPTANCE: A3 -- market_mode gates the ORDER, not the scan ----------


@pytest.mark.parametrize("mode", [MarketMode.STALE, MarketMode.OFF_HOURS, MarketMode.CLOSED])
def test_non_normal_market_mode_blocks_the_order_but_not_the_card(
    tmp_path: Path, mode: MarketMode
) -> None:
    """ARCHITECTURE.md section 8, defect A3."""
    clock = SimClock(T0)
    session, cards, broker, _ = build(tmp_path, clock)
    session.step(snapshot(mode), OverlayState())
    assert len(cards) == 1
    assert broker.fills(T0) == ()


def test_a_stale_snapshot_is_counted(tmp_path: Path) -> None:
    clock = SimClock(T0)
    session, _, _, _ = build(tmp_path, clock)
    session.step(snapshot(MarketMode.STALE), OverlayState())
    assert session.stats.stale_snapshots == 1


# --- live_eligible is honoured -------------------------------------------


def test_a_non_live_eligible_enter_card_places_no_order(tmp_path: Path) -> None:
    """ARCHITECTURE.md section 3.4: "ENTER, but not with real money"."""

    class LogOnly(AlwaysEnter):
        def evaluate(self, snap, feats, state) -> Decision:  # type: ignore[no-untyped-def]
            base = super().evaluate(snap, feats, state)
            return Decision(
                verdict=base.verdict,
                side=base.side,
                instrument=base.instrument,
                size_lots=base.size_lots,
                exit_plan=None,
                degraded_inputs=(),
                reasoning=base.reasoning,
                config_stamp=base.config_stamp,
                live_eligible=False,
            )

    clock = SimClock(T0)
    session, cards, broker, _ = build(tmp_path, clock, strategy=LogOnly())
    session.step(snapshot(), OverlayState())
    assert cards[0][1].verdict is Verdict.ENTER
    assert broker.fills(T0) == (), "a LOG-ONLY card placed an order"


def test_a_skip_card_is_persisted_in_full(tmp_path: Path) -> None:
    """the strategy spec: "a SKIP is evidence, and is logged in full"."""

    class AlwaysSkip(StrategyBase):
        name, version = "skip", "1.0.0"

        def evaluate(self, snap, feats, state) -> Decision:  # type: ignore[no-untyped-def]
            return Decision(
                verdict=Verdict.SKIP,
                side=None,
                instrument=None,
                size_lots=0,
                exit_plan=None,
                degraded_inputs=("pcr",),
                reasoning={"why": "no signal"},
                config_stamp="e912ba6a",
            )

    clock = SimClock(T0)
    session, cards, _, _ = build(tmp_path, clock, strategy=AlwaysSkip())
    session.step(snapshot(), OverlayState())
    assert len(cards) == 1
    assert cards[0][1].degraded_inputs == ("pcr",)
    assert session.stats.verdicts == {"skip": 1}


# --- F-104: fills are threaded into on_fill and advance strategy state ----


class EnterThenHold(StrategyBase):
    """Enters once, then SKIPs -- but only if on_fill actually ran.

    `evaluate` reads `state.data["filled"]`, which `evaluate` cannot set (it is
    pure). Only `on_fill` can. So a second ENTER means the loop never called
    `on_fill`, which is exactly the F-104 defect.
    """

    name, version = "enter_then_hold", "1.0.0"

    def cleared_modes(self) -> frozenset[Mode]:
        return frozenset({Mode.PAPER})

    def on_session_start(self, ctx: SessionContext) -> StrategyState:
        return StrategyState(data={"filled": 0})

    def evaluate(self, snap, feats, state: StrategyState) -> Decision:  # type: ignore[no-untyped-def]
        if state.data["filled"] > 0:
            return Decision(
                verdict=Verdict.SKIP,
                side=None,
                instrument=None,
                size_lots=0,
                exit_plan=None,
                degraded_inputs=(),
                reasoning={"why": "already filled"},
                config_stamp="e912ba6a",
            )
        return Decision(
            verdict=Verdict.ENTER,
            side=Side.CE,
            instrument=INST,
            size_lots=1,
            exit_plan=None,
            degraded_inputs=(),
            reasoning={"why": "first entry"},
            config_stamp="e912ba6a",
            live_eligible=True,
        )

    def on_fill(self, fill, pos, state: StrategyState) -> StrategyState:  # type: ignore[no-untyped-def]
        n = state.data["filled"] + 1
        return state.with_(filled=n, last_qty=None if pos is None else pos.qty)


def test_a_fill_is_threaded_into_on_fill_and_changes_strategy_state(tmp_path: Path) -> None:
    """docs/FINDINGS.md F-104. Before the fix, `on_fill` was never called and
    `self._state` never advanced, so the second step would ENTER again."""
    clock = SimClock(T0)
    records: list[ExecutionRecord] = []
    session, _cards, broker, _ = build(tmp_path, clock, strategy=EnterThenHold(), records=records)

    first = session.step(snapshot(), OverlayState())
    assert first.verdict is Verdict.ENTER
    assert len(broker.fills(T0)) == 1
    assert session.stats.fills_recorded == 1

    clock.advance(timedelta(seconds=1))
    second = session.step(snapshot(ts=T0 + timedelta(seconds=1)), OverlayState())
    assert second.verdict is Verdict.SKIP, "on_fill never advanced the state (F-104)"
    assert session.stats.orders_placed == 1


def test_the_execution_sink_receives_the_order_fills_and_position(tmp_path: Path) -> None:
    clock = SimClock(T0)
    records: list[ExecutionRecord] = []
    session, _, _, _ = build(tmp_path, clock, strategy=EnterThenHold(), records=records)
    session.step(snapshot(), OverlayState())

    assert len(records) == 1
    rec = records[0]
    assert rec.decision.verdict is Verdict.ENTER
    assert len(rec.new_fills) == 1
    assert rec.position is not None and rec.position.qty == 65  # 1 lot * lot_size
    assert rec.tracked.broker_order_id is not None


def test_a_fill_is_processed_exactly_once(tmp_path: Path) -> None:
    """Broker fills are cumulative; the second step must not re-handle the first
    fill. `EnterThenHold` SKIPs on step 2, so no NEW fill -- and the counter
    must stay at 1."""
    clock = SimClock(T0)
    records: list[ExecutionRecord] = []
    session, _, _, _ = build(tmp_path, clock, strategy=EnterThenHold(), records=records)

    session.step(snapshot(), OverlayState())
    clock.advance(timedelta(seconds=1))
    session.step(snapshot(ts=T0 + timedelta(seconds=1)), OverlayState())

    assert session.stats.fills_recorded == 1
    assert len(records) == 1


def test_no_fill_no_on_fill_for_a_skip(tmp_path: Path) -> None:
    class AlwaysSkip(StrategyBase):
        name, version = "s", "1.0.0"

        def evaluate(self, snap, feats, state) -> Decision:  # type: ignore[no-untyped-def]
            return Decision(Verdict.SKIP, None, None, 0, None, (), {"w": "x"}, "e912ba6a")

    clock = SimClock(T0)
    records: list[ExecutionRecord] = []
    session, _, _, _ = build(tmp_path, clock, strategy=AlwaysSkip(), records=records)
    session.step(snapshot(), OverlayState())
    assert session.stats.fills_recorded == 0
    assert records == []


# --- capability refusal stops the session before it starts ---------------


def test_a_refused_capability_check_prevents_construction(tmp_path: Path) -> None:
    """ARCHITECTURE.md section 4: REFUSE means startup fails LOUDLY."""
    clock = SimClock(T0)
    broker = PaperBroker(clock=clock)
    risk = cap.resolve(200_000.0, RISK_CFG)
    with pytest.raises(AlgoFrameworkError, match="capability check refused"):
        Session(
            strategy=AlwaysEnter(),
            clock=clock,
            order_manager=OrderManager(
                broker, clock=clock, limiter=OpsLimiter(clock=clock), risk=risk
            ),
            schedule=SessionSchedule(eod_flat_at=time(15, 15)),
            context=SessionContext(
                trade_date=date(2026, 8, 31),
                underlying="NIFTY",
                config_stamp="x",
                lot_size=65,
                session_capital=1.0,
            ),
            run_plan=RunPlan(
                outcome=Outcome.REFUSE,
                strategy="s",
                mode=Mode.PAPER,
                source="t",
                reasons=("required feature missing",),
            ),
            card_sink=lambda s, d: None,
            heartbeat=Heartbeat(clock=clock, alerter=Alerter(sinks=())),
            alerter=Alerter(sinks=()),
        )


# --- F-007: the EOD time must be supplied, never defaulted ---------------


def test_the_eod_flat_time_has_no_default() -> None:
    """docs/FINDINGS.md F-007: three documents disagree (15:15 / 15:25 / 15:35).

    A session must not start on a guess about when to flatten.
    """
    import inspect

    params = inspect.signature(SessionSchedule).parameters
    assert params["eod_flat_at"].default is inspect.Parameter.empty


def test_flatten_must_precede_engine_stop() -> None:
    with pytest.raises(ValueError, match="must precede"):
        SessionSchedule(eod_flat_at=time(15, 30), engine_stop_at=time(15, 30))


def test_should_flatten_and_stop_fire_at_their_times(tmp_path: Path) -> None:
    clock = SimClock(T0)
    session, _, _, _ = build(tmp_path, clock)
    assert not session.should_flatten(ist_at(2026, 8, 31, 15, 14))
    assert session.should_flatten(ist_at(2026, 8, 31, 15, 15))
    assert not session.should_stop(ist_at(2026, 8, 31, 15, 29))
    assert session.should_stop(ist_at(2026, 8, 31, 15, 30))


def test_market_window_classification(tmp_path: Path) -> None:
    clock = SimClock(T0)
    session, _, _, _ = build(tmp_path, clock)
    assert session.market_window(ist_at(2026, 8, 31, 10, 15)) is MarketMode.NORMAL
    assert session.market_window(ist_at(2026, 8, 31, 9, 14)) is MarketMode.OFF_HOURS
    assert session.market_window(ist_at(2026, 8, 31, 15, 36)) is MarketMode.OFF_HOURS
    assert session.market_window(ist_at(2026, 8, 29, 10, 15)) is MarketMode.CLOSED  # Saturday


# --- heartbeat ------------------------------------------------------------


def test_feed_loss_alerts_within_sixty_seconds(tmp_path: Path) -> None:
    """PLAN.md Phase 5: "Heartbeat alert within 60s of feed loss"."""
    clock = SimClock(T0)
    alerter = Alerter(sinks=())
    hb = Heartbeat(clock=clock, alerter=alerter)
    hb.record_tick(clock.now())

    clock.advance(timedelta(seconds=59))
    assert not hb.check().feed_lost
    assert alerter.critical_count() == 0

    clock.advance(timedelta(seconds=2))
    assert hb.check().feed_lost
    assert alerter.critical_count() == 1


def test_feed_loss_alerts_once_per_outage_not_once_per_loop(tmp_path: Path) -> None:
    """A heartbeat that alerts every iteration gets muted, and a muted alert
    looks like coverage."""
    clock = SimClock(T0)
    alerter = Alerter(sinks=())
    hb = Heartbeat(clock=clock, alerter=alerter)
    hb.record_tick(clock.now())
    clock.advance(timedelta(seconds=90))

    for _ in range(10):
        hb.check()
    assert alerter.critical_count() == 1

    hb.record_tick(clock.now())
    assert any(a.reason == "feed_recovered" for a in alerter.raised())


def test_a_broken_alert_sink_does_not_stop_the_session() -> None:
    """The thing you were alerting about is still happening."""

    def broken(alert) -> None:  # type: ignore[no-untyped-def]
        raise OSError("pager is down")

    alerter = Alerter(sinks=(broken,))
    alerter.raise_alert(Severity.CRITICAL, "feed_lost", "gone", ts=T0)
    assert alerter.sink_failures == 1
    assert alerter.critical_count() == 1
