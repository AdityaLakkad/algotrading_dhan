"""Tests that deliberately attack the Phase 0 invariants.

WORKFLOW.md section 8: "Lookahead bugs pass every conventional test suite. The
only defence is a suite that attacks." Each of these must fail LOUDLY. A test
that passes because the system produced a plausible value is a failed test.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from algoframework.core.clock import SimClock, ist_at, to_ist
from algoframework.core.config import compute_stamp, load_config, resolve_armed
from algoframework.core.contracts import Instrument, OrderRequest
from algoframework.core.errors import ClockError, ConfigError, NaiveDatetimeError
from algoframework.persistence.migrations_runner import connect

pytestmark = pytest.mark.adversarial

INST = Instrument(
    security_id="47005",
    symbol="NIFTY-Sep2026-24500-CE",
    underlying="NIFTY",
    exchange_segment="NSE_D",
    instrument_type="OPTIDX",
    lot_size=65,
    tick_size=0.05,
    strike=24500.0,
    option_type="CE",
)


# --- attack the clock ----------------------------------------------------


def test_host_clock_set_to_utc_does_not_shift_the_session() -> None:
    """PLAN.md Phase 5 drill. A UTC host must not turn 10:15 into 04:45."""
    assert to_ist(datetime(2026, 8, 26, 4, 45, tzinfo=UTC)).hour == 10


def test_naive_timestamp_cannot_enter_the_system() -> None:
    with pytest.raises(NaiveDatetimeError):
        SimClock(datetime(2026, 8, 26, 10, 15))


def test_ticks_delivered_out_of_order_are_refused() -> None:
    """WORKFLOW.md section 8: deliver ticks out of order."""
    clock = SimClock(ist_at(2026, 8, 26, 10, 15))
    clock.advance(timedelta(seconds=5))
    with pytest.raises(ClockError, match="backwards"):
        clock.set_to(ist_at(2026, 8, 26, 10, 14))


# --- attack the arming gate ----------------------------------------------


def test_no_single_gate_can_arm(repo_root: Path) -> None:
    """GUARDRAILS.md section 2 rule 2. Any two of three -> paper."""
    lc = load_config(repo_root / "config/framework.yaml")
    # Arm the config in memory only, and clear the [KD-CONFIRM] block so this
    # test exercises the three gates rather than the pending-items guard.
    armed_cfg = lc.config.model_copy(
        update={
            "execution": lc.config.execution.model_copy(update={"armed": True}),
            "kd_confirm_pending": (),
        }
    )
    env_on = {"ALGOFRAMEWORK_EXECUTION_ARMED": "1"}
    env_off: dict[str, str] = {}

    # All three -> armed.
    assert resolve_armed(armed_cfg, cli_armed=True, env=env_on) is True
    # Any one missing -> paper.
    assert resolve_armed(armed_cfg, cli_armed=False, env=env_on) is False
    assert resolve_armed(armed_cfg, cli_armed=True, env=env_off) is False
    assert (
        resolve_armed(
            lc.config.model_copy(update={"kd_confirm_pending": ()}), cli_armed=True, env=env_on
        )
        is False
    )


def test_arming_is_blocked_while_kd_confirm_is_pending(repo_root: Path) -> None:
    """PLAN.md Phase 4: arming blocked while any [KD-CONFIRM] is unresolved."""
    lc = load_config(repo_root / "config/framework.yaml")
    assert lc.config.kd_confirm_pending, "expected pending items in the committed config"
    armed = lc.config.model_copy(
        update={"execution": lc.config.execution.model_copy(update={"armed": True})}
    )
    with pytest.raises(ConfigError, match="KD-CONFIRM"):
        resolve_armed(armed, cli_armed=True, env={"ALGOFRAMEWORK_EXECUTION_ARMED": "1"})


def test_committed_config_is_disarmed(repo_root: Path) -> None:
    """GUARDRAILS.md section 2 rule 1, asserted against the real file."""
    lc = load_config(repo_root / "config/framework.yaml")
    assert lc.config.execution.armed is False
    assert lc.config.execution.broker == "paper"
    assert lc.config.execution.adverse_adds.enabled is False  # A1 unresolved


# --- attack the order path ----------------------------------------------


def test_an_untagged_order_cannot_be_smuggled_through() -> None:
    """I10. Not validated away -- unconstructable."""
    for tag in ("", "   ", "\t"):
        with pytest.raises(ValueError):
            OrderRequest(
                instrument=INST,
                side="BUY",
                qty=65,
                order_type="MARKET",
                price=None,
                idempotency_key="k",
                strategy_tag=tag,
            )


def test_order_with_no_idempotency_key_is_refused() -> None:
    with pytest.raises(ValueError, match="idempotency_key"):
        OrderRequest(
            instrument=INST,
            side="BUY",
            qty=65,
            order_type="MARKET",
            price=None,
            idempotency_key="",
            strategy_tag="demo",
        )


@pytest.mark.parametrize("qty", [0, -1, -65])
def test_nonpositive_quantity_is_refused(qty: int) -> None:
    with pytest.raises(ValueError, match="qty"):
        OrderRequest(
            instrument=INST,
            side="BUY",
            qty=qty,
            order_type="MARKET",
            price=None,
            idempotency_key="k",
            strategy_tag="demo",
        )


def test_limit_order_without_a_price_is_refused() -> None:
    """A LIMIT order with no price becomes a market order at the broker."""
    with pytest.raises(ValueError, match="price"):
        OrderRequest(
            instrument=INST,
            side="BUY",
            qty=65,
            order_type="LIMIT",
            price=None,
            idempotency_key="k",
            strategy_tag="demo",
        )


# --- attack the audit trail ---------------------------------------------


def test_rewriting_history_is_refused_by_the_database(tmp_path: Path) -> None:
    """GUARDRAILS.md section 2 rule 9, attacked directly."""
    conn = connect(tmp_path / "t.db")
    conn.execute(
        "INSERT INTO audit (config_stamp, ts, event_type, payload, prev_hash, row_hash)"
        " VALUES ('abc12345','2026-08-26T10:15:00+05:30','order_placed','{}','0','h1')"
    )
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE audit SET payload='{\"tampered\":true}' WHERE seq=1")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM audit")


# --- attack the stamp ----------------------------------------------------


def test_nan_cannot_enter_the_stamp() -> None:
    """A float that does not round-trip would make cohort identity unstable."""
    with pytest.raises(ValueError):
        compute_stamp({"risk": {"per_trade_pct": float("nan")}})
    with pytest.raises(ValueError):
        compute_stamp({"risk": {"per_trade_pct": float("inf")}})


def test_a_reordered_but_identical_config_keeps_its_cohort() -> None:
    """Reformatting a YAML file must not orphan six months of evidence."""
    assert compute_stamp({"a": {"x": 1, "y": 2}}) == compute_stamp({"a": {"y": 2, "x": 1}})
