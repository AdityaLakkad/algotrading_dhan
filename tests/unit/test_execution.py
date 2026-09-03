"""Execution layer. PLAN.md Phase 4 acceptance criteria."""

from __future__ import annotations

import dataclasses
from datetime import timedelta
from typing import Literal

import pytest

from algoframework.core.clock import SimClock, ist_at
from algoframework.core.config import RiskConfig
from algoframework.core.contracts import (
    Fill,
    Instrument,
    OrderRequest,
    OrderState,
    Position,
)
from algoframework.core.errors import AlgoFrameworkError
from algoframework.execution.broker.paper import PaperBroker, PaperBrokerError
from algoframework.execution.ops_limiter import OpsLimiter
from algoframework.execution.order_manager import (
    DuplicateOrder,
    OrderManager,
    OrderRefused,
    idempotency_key,
)
from algoframework.execution.position_manager import PositionManager
from algoframework.execution.reconcile import reconcile
from algoframework.risk import capital as cap
from algoframework.risk.overlay import OverlayState
from algoframework.risk.overlay import evaluate as overlay_evaluate
from algoframework.risk.sizing import size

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


@pytest.fixture()
def risk() -> cap.ResolvedRisk:
    return cap.resolve(200_000.0, RISK_CFG)


def make_manager(clock: SimClock, risk: cap.ResolvedRisk) -> tuple[OrderManager, PaperBroker]:
    broker = PaperBroker(clock=clock)
    broker.set_reference_price(INST.security_id, 140.0)
    limiter = OpsLimiter(clock=clock, per_second=5, per_minute=250, per_day=7000)
    return OrderManager(broker, clock=clock, limiter=limiter, risk=risk), broker


def req(key: str = "k1", qty: int = 65) -> OrderRequest:
    return OrderRequest(
        instrument=INST,
        side="BUY",
        qty=qty,
        order_type="MARKET",
        price=None,
        idempotency_key=key,
        strategy_tag="example_momentum",
    )


# --- ACCEPTANCE: idempotency ---------------------------------------------


def test_duplicate_key_is_refused_with_nothing_on_the_wire(risk) -> None:  # type: ignore[no-untyped-def]
    """PLAN.md: "Duplicate idempotency key -> refused, nothing on the wire"."""
    clock = SimClock(T0)
    manager, broker = make_manager(clock, risk)
    manager.place(req("k1"), OverlayState())
    assert len(broker.fills(T0)) == 1

    with pytest.raises(DuplicateOrder):
        manager.place(req("k1"), OverlayState())
    assert len(broker.fills(T0)) == 1, "the duplicate reached the broker"


def test_idempotency_key_is_deterministic_but_distinguishes_intents() -> None:
    def key(qty: int = 65, sequence: int = 1) -> str:
        return idempotency_key(
            strategy_tag="s",
            security_id="46991",
            side="BUY",
            qty=qty,
            trade_date="2026-08-31",
            sequence=sequence,
        )

    assert key() == key(), "the same intent must collide"
    assert key(sequence=1) != key(sequence=2), "a deliberate second order must not collide"
    assert key(qty=65) != key(qty=130), "a different size is a different order"


# --- ACCEPTANCE: ack timeout polls, never resubmits -----------------------


def test_ack_timeout_polls_status_and_never_resubmits(risk) -> None:  # type: ignore[no-untyped-def]
    """PLAN.md: "Ack timeout -> status poll, never blind resubmit".

    GUARDRAILS.md rule 5: never assume a sent order didn't fill.
    """
    clock = SimClock(T0)
    manager, broker = make_manager(clock, risk)
    manager.place(req("k1"), OverlayState())
    before = len(broker.fills(T0))

    status = manager.resolve_ack_timeout("k1")
    assert status.state is OrderState.FILLED
    assert len(broker.fills(T0)) == before, "polling created a second order"


def test_there_is_no_resubmit_method_at_all() -> None:
    """The structural half: you cannot call what does not exist."""
    surface = [n for n in dir(OrderManager) if not n.startswith("_")]
    assert not any("resubmit" in n or "retry" in n for n in surface), surface


# --- ACCEPTANCE: A5 -- the overlay is unreachable around -------------------


def test_locks_block_orders(risk) -> None:  # type: ignore[no-untyped-def]
    """GUARDRAILS.md I7 / defect A5."""
    clock = SimClock(T0)
    manager, broker = make_manager(clock, risk)
    with pytest.raises(OrderRefused, match="overlay refused"):
        manager.place(req("k1"), OverlayState(kill_file_present=True))
    assert broker.fills(T0) == (), "an order reached the broker under a kill file"


def test_the_manager_owns_the_broker_so_there_is_no_way_around_it(risk) -> None:  # type: ignore[no-untyped-def]
    """A5 closed structurally: nothing else holds a broker reference.

    `place()` takes no bypass argument, and there is no public accessor
    returning the broker.
    """
    import inspect

    params = set(inspect.signature(OrderManager.place).parameters)
    assert params == {"self", "req", "overlay_state", "is_add"}
    surface = [n for n in dir(OrderManager) if not n.startswith("_")]
    assert not any("broker" in n for n in surface), surface


def test_a_live_broker_behind_a_disarmed_manager_refuses_at_construction(risk) -> None:  # type: ignore[no-untyped-def]
    clock = SimClock(T0)

    class Liveish(PaperBroker):
        name = "liveish"

        def capabilities(self):  # type: ignore[no-untyped-def]
            base = super().capabilities()
            return dataclasses.replace(base, places_real_orders=True)

    with pytest.raises(OrderRefused, match="disarmed"):
        OrderManager(
            Liveish(clock=clock),
            clock=clock,
            limiter=OpsLimiter(clock=clock),
            risk=risk,
            armed=False,
        )


# --- ACCEPTANCE: OPS limiter ---------------------------------------------


def test_ops_limiter_caps_at_five_per_second() -> None:
    """PLAN.md: "OPS limiter caps at 5/s, 250/min, 7000/day under a burst"."""
    clock = SimClock(T0)
    limiter = OpsLimiter(clock=clock, per_second=5, per_minute=250, per_day=7000)
    allowed = sum(1 for _ in range(20) if limiter.consume().allowed)
    assert allowed == 5
    clock.advance(timedelta(seconds=1))
    assert limiter.consume().allowed


def test_ops_limiter_caps_per_minute_and_per_day() -> None:
    """The property, not a count: no 60-second window ever exceeds per_minute,
    and the daily budget is absolute."""
    clock = SimClock(T0)
    limiter = OpsLimiter(clock=clock, per_second=5, per_minute=10, per_day=12)
    stamps: list[object] = []
    for _ in range(400):
        if limiter.consume().allowed:
            stamps.append(clock.now())
        clock.advance(timedelta(milliseconds=300))

    assert len(stamps) <= 12, "daily budget exceeded"
    for i, start in enumerate(stamps):
        window = [t for t in stamps[i:] if (t - start) < timedelta(minutes=1)]  # type: ignore[operator]
        assert len(window) <= 10, f"{len(window)} orders inside one minute from {start}"


def test_ops_limiter_daily_budget_is_absolute() -> None:
    clock = SimClock(T0)
    limiter = OpsLimiter(clock=clock, per_second=5, per_minute=1000, per_day=3)
    sent = 0
    for _ in range(50):
        if limiter.consume().allowed:
            sent += 1
        clock.advance(timedelta(seconds=2))
    assert sent == 3
    assert limiter.check().window == "per_day"


def test_configuring_above_the_sebi_ceiling_is_refused() -> None:
    """GUARDRAILS.md section 6: fewer than 10 orders/second, and we run at half."""
    with pytest.raises(ValueError, match="SEBI ceiling"):
        OpsLimiter(clock=SimClock(T0), per_second=10)


# --- ACCEPTANCE: I6 -- position from fills only ---------------------------


def test_position_has_no_public_mutators() -> None:
    """GUARDRAILS.md I6: built by PositionManager.from_fills(), nothing else."""
    assert Position.__dataclass_params__.frozen is True  # type: ignore[attr-defined]
    surface = [n for n in dir(PositionManager) if not n.startswith("_")]
    assert "from_fills" in surface
    assert not any(n.startswith("set_") or n.startswith("update_") for n in surface), surface


def test_booking_does_not_change_ref_qty() -> None:
    """the strategy spec: ref_qty is the largest size EVER held, so the
    trail's rupee<->price conversion is stable across booking."""

    def fill(i: int, side: Literal["BUY", "SELL"], qty: int, px: float) -> Fill:
        return Fill(f"F{i}", "O1", INST, side, qty, px, T0 + timedelta(minutes=i), "s")

    opened = PositionManager.from_fills((fill(1, "BUY", 130, 100.0),))
    booked = PositionManager.from_fills((fill(1, "BUY", 130, 100.0), fill(2, "SELL", 65, 140.0)))
    assert opened is not None and booked is not None
    assert opened.ref_qty == booked.ref_qty == 130
    assert booked.qty == 65
    assert booked.avg_price == 100.0, "booking must not move the cost basis"
    assert booked.realized_pnl == pytest.approx(2600.0)


def test_a_fully_closed_position_is_none_not_zero_qty() -> None:
    def fill(i: int, side: Literal["BUY", "SELL"], qty: int, px: float) -> Fill:
        return Fill(f"F{i}", "O1", INST, side, qty, px, T0 + timedelta(minutes=i), "s")

    assert (
        PositionManager.from_fills((fill(1, "BUY", 65, 100.0), fill(2, "SELL", 65, 110.0))) is None
    )


# --- ACCEPTANCE: reconciliation ------------------------------------------


def test_reconcile_detects_a_position_the_broker_does_not_report(risk) -> None:  # type: ignore[no-untyped-def]
    """GUARDRAILS.md section 4: disagreement halts orders and alerts."""
    clock = SimClock(T0)
    broker = PaperBroker(clock=clock)
    local = PositionManager.from_fills((Fill("F1", "O1", INST, "BUY", 65, 100.0, T0, "s"),))
    assert local is not None
    result = reconcile((local,), broker, now=clock.now(), since=T0)
    assert not result.agreed
    assert result.must_halt_orders
    assert result.discrepancies[0].broker_qty == 0


def test_reconcile_agrees_when_it_should(risk) -> None:  # type: ignore[no-untyped-def]
    clock = SimClock(T0)
    manager, broker = make_manager(clock, risk)
    manager.place(req("k1"), OverlayState())
    result = reconcile(broker.positions(), broker, now=clock.now(), since=T0)
    assert result.agreed and not result.must_halt_orders


def test_restart_rebuilds_the_position_from_broker_fills(risk) -> None:  # type: ignore[no-untyped-def]
    """PLAN.md drill: kill mid-position, restart, rebuild from BROKER fills."""
    from algoframework.execution.reconcile import rebuild_from_broker

    clock = SimClock(T0)
    manager, broker = make_manager(clock, risk)
    manager.place(req("k1"), OverlayState())

    # Everything local is gone. Only the broker remembers.
    rebuilt = rebuild_from_broker(broker, since=T0)
    assert len(rebuilt) == 1 and rebuilt[0].qty == 65


# --- overlay --------------------------------------------------------------


def test_soft_lock_is_sticky(risk) -> None:  # type: ignore[no-untyped-def]
    """GUARDRAILS.md section 4: "no release on recovery"."""
    recovered = OverlayState(day_pnl=+5000.0, soft_locked=True)
    verdict = overlay_evaluate(recovered, risk, now=T0)
    assert not verdict.allowed
    assert any("soft lock" in r for r in verdict.reasons)


def test_streak_halves_at_two_and_flattens_at_three(risk) -> None:  # type: ignore[no-untyped-def]
    """PLAN.md: "2 losses -> size x 0.5; 3 losses -> flat"."""
    assert overlay_evaluate(OverlayState(consecutive_losses=2), risk, now=T0).size_factor == 0.5
    assert not overlay_evaluate(OverlayState(consecutive_losses=3), risk, now=T0).allowed


def test_cooldown_applies_to_entries_not_adds(risk) -> None:  # type: ignore[no-untyped-def]
    """the strategy spec: 15 min cooldown, same index."""
    state = OverlayState(last_exit_at=T0 - timedelta(minutes=5))
    assert not overlay_evaluate(state, risk, now=T0).allowed
    assert overlay_evaluate(state, risk, now=T0, is_add=True).allowed
    later = OverlayState(last_exit_at=T0 - timedelta(minutes=16))
    assert overlay_evaluate(later, risk, now=T0).allowed


def test_vix_panic_freezes_adds_only(risk) -> None:  # type: ignore[no-untyped-def]
    state = OverlayState(vix=21.0)
    assert overlay_evaluate(state, risk, now=T0).allowed
    assert not overlay_evaluate(state, risk, now=T0, is_add=True).allowed


def test_slippage_halt(risk) -> None:  # type: ignore[no-untyped-def]
    assert not overlay_evaluate(OverlayState(slippage_bps=61.0), risk, now=T0).allowed
    assert overlay_evaluate(OverlayState(slippage_bps=59.0), risk, now=T0).allowed


# --- sizing ---------------------------------------------------------------


def test_sizing_reduces_until_the_per_trade_cap_fits(risk) -> None:  # type: ignore[no-untyped-def]
    """Rs 5,000 at Rs 2L. Risk per unit 40 => 65 units is Rs 2,600, 130 is Rs 5,200."""
    result = size(requested_lots=2, lot_size=65, entry_price=140.0, stop_price=100.0, risk=risk)
    assert result.lots == 1
    assert result.capped_by == "per_trade_risk"
    assert result.worst_case_loss <= risk.per_trade_max_loss


def test_sizing_never_increases(risk) -> None:  # type: ignore[no-untyped-def]
    result = size(requested_lots=1, lot_size=65, entry_price=140.0, stop_price=139.0, risk=risk)
    assert result.lots == 1


def test_streak_factor_floors_rather_than_rounding_up(risk) -> None:  # type: ignore[no-untyped-def]
    """F-052: 1 lot x 0.5. Rounding up would make the brake a no-op."""
    result = size(
        requested_lots=1,
        lot_size=65,
        entry_price=140.0,
        stop_price=139.0,
        risk=risk,
        size_factor=0.5,
    )
    assert result.lots == 0 and not result.is_tradeable


def test_stop_above_entry_is_refused(risk) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(AlgoFrameworkError, match="not below entry"):
        size(requested_lots=1, lot_size=65, entry_price=100.0, stop_price=100.0, risk=risk)


# --- paper broker ---------------------------------------------------------


def test_paper_slippage_always_costs_money(risk) -> None:  # type: ignore[no-untyped-def]
    """ARCHITECTURE.md section 2: ref +/- 0.05%, always against us."""
    clock = SimClock(T0)
    broker = PaperBroker(clock=clock)
    broker.set_reference_price(INST.security_id, 100.0)
    buy = broker.place(req("k1"))
    fills = broker.fills(T0)
    assert fills[0].price == pytest.approx(100.05)

    sell = OrderRequest(
        instrument=INST,
        side="SELL",
        qty=65,
        order_type="MARKET",
        price=None,
        idempotency_key="k2",
        strategy_tag="s",
    )
    broker.place(sell)
    assert broker.fills(T0)[1].price == pytest.approx(99.95)
    del buy, sell


def test_paper_refuses_to_invent_a_fill_price() -> None:
    """GUARDRAILS.md section 0: no reference price means no fill, not a guess."""
    broker = PaperBroker(clock=SimClock(T0))
    with pytest.raises(PaperBrokerError, match="refusing to invent"):
        broker.place(req("k1"))


def test_paper_never_places_real_orders() -> None:
    assert PaperBroker(clock=SimClock(T0)).capabilities().places_real_orders is False


# --- ACCEPTANCE: bounded chase -------------------------------------------


def test_chase_is_bounded_to_three_steps(risk) -> None:  # type: ignore[no-untyped-def]
    """PLAN.md: "Bounded chase: 3 steps, 0.3% band, then stop".

    Unbounded, a chase follows the market away from you and turns a limit order
    into a market order at the worst available price.
    """
    clock = SimClock(T0)
    broker = PaperBroker(clock=clock)
    broker.set_reference_price(INST.security_id, 140.0)
    limiter = OpsLimiter(clock=clock)
    manager = OrderManager(broker, clock=clock, limiter=limiter, risk=risk)

    limit = OrderRequest(
        instrument=INST,
        side="BUY",
        qty=65,
        order_type="LIMIT",
        price=139.0,
        idempotency_key="k1",
        strategy_tag="s",
    )
    manager.place(limit, OverlayState())

    # PaperBroker fills instantly, so re-open the tracked order to exercise chase.
    manager.get("k1").state = OrderState.OPEN
    for step in (1, 2, 3):
        manager.chase("k1", reference_price=140.0, step=step)

    with pytest.raises(OrderRefused, match="chase exhausted"):
        manager.chase("k1", reference_price=140.0, step=4)


def test_chase_stays_inside_the_band(risk) -> None:  # type: ignore[no-untyped-def]
    """0.3% of 140 is 0.42, so the worst chase price is 140.42."""
    clock = SimClock(T0)
    broker = PaperBroker(clock=clock)
    broker.set_reference_price(INST.security_id, 140.0)
    manager = OrderManager(broker, clock=clock, limiter=OpsLimiter(clock=clock), risk=risk)
    manager.place(
        OrderRequest(
            instrument=INST,
            side="BUY",
            qty=65,
            order_type="LIMIT",
            price=139.0,
            idempotency_key="k1",
            strategy_tag="s",
        ),
        OverlayState(),
    )
    manager.get("k1").state = OrderState.OPEN
    ack = manager.chase("k1", reference_price=140.0, step=3)
    assert ack.raw["price"] == pytest.approx(140.42, abs=0.01)


def test_a_terminal_order_cannot_be_chased(risk) -> None:  # type: ignore[no-untyped-def]
    clock = SimClock(T0)
    manager, _ = make_manager(clock, risk)
    manager.place(req("k1"), OverlayState())  # PaperBroker fills immediately
    with pytest.raises(OrderRefused, match="nothing to chase"):
        manager.chase("k1", reference_price=140.0, step=1)
