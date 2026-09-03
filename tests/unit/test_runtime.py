"""Preflight, metrics and the persistence substrate. PLAN.md Phase 5."""

from __future__ import annotations

import json
import zlib
from datetime import UTC, date, timedelta
from pathlib import Path

import pytest

from algoframework.core.clock import SimClock, ist_at
from algoframework.core.contracts import MarketMode, Snapshot, SourceCapabilities
from algoframework.data.sources.dhan_auth import TokenInfo
from algoframework.observability.metrics import Metrics
from algoframework.persistence.decision_log import DecisionLog, serialise_snapshot
from algoframework.persistence.migrations_runner import connect
from algoframework.runtime.preflight import (
    Preflight,
    PreflightFailed,
    check_config_stamp,
    check_host_timezone,
    check_lot_size,
    check_market_calendar,
    check_token_survives_session,
)

T0 = ist_at(2026, 8, 31, 9, 0)


def snapshot(ts=T0) -> Snapshot:  # type: ignore[no-untyped-def]
    return Snapshot(
        underlying="NIFTY",
        spot=24150.0,
        vix=14.0,
        chain={},
        candles={},
        market_mode=MarketMode.NORMAL,
        ts=ts,
        source_caps=SourceCapabilities(name="t", granularity=None, fields={}),
    )


# --- preflight ------------------------------------------------------------


def test_preflight_runs_all_four_layers() -> None:
    """PLAN.md Phase 5: four layers, all must pass."""
    clock = SimClock(T0)
    pf = (
        Preflight(clock=clock)
        .add(1, "timezone", check_host_timezone(clock))
        .add(2, "lot size", check_lot_size(lambda: 65, "NIFTY"))
        .add(3, "calendar", check_market_calendar(date(2026, 8, 31), ()))
        .add(4, "stamp", check_config_stamp("e912ba6a", "e912ba6a"))
    )
    report = pf.run()
    assert report.passed
    assert {r.layer for r in report.results} == {1, 2, 3, 4}


def test_preflight_collects_every_failure_not_just_the_first() -> None:
    """An operator at 09:00 wants the full list, not one problem at a time."""
    clock = SimClock(T0)
    pf = (
        Preflight(clock=clock)
        .add(2, "lot size", check_lot_size(lambda: 0, "NIFTY"))
        .add(4, "stamp", check_config_stamp("aaaa", "bbbb"))
    )
    report = pf.run()
    assert not report.passed
    assert len(report.failures) == 2


def test_preflight_refuses_a_non_ist_host() -> None:
    """PLAN.md Phase 5 drill: "Host clock set to UTC -> preflight refuses"."""
    from datetime import datetime

    class UtcClock:
        def now(self) -> datetime:
            return datetime(2026, 8, 31, 9, 0, tzinfo=UTC)

        def today(self) -> date:
            return date(2026, 8, 31)

    report = Preflight(clock=UtcClock()).add(1, "timezone", check_host_timezone(UtcClock())).run()
    assert not report.passed
    assert "expected 5:30:00" in report.failures[0].detail


def test_preflight_refuses_a_token_that_dies_midsession() -> None:
    """docs/FINDINGS.md F-077. Valid now, dead at 11:27, with a position open."""
    clock = SimClock(ist_at(2026, 8, 31, 9, 0))
    dies_at_1127 = TokenInfo(
        client_id="1109345479",
        issued_at=ist_at(2026, 8, 30, 11, 27),
        expires_at=ist_at(2026, 8, 31, 11, 27),
        consumer_type="SELF",
        partner_id="",
    )
    report = (
        Preflight(clock=clock)
        .add(1, "token", check_token_survives_session(lambda: dies_at_1127, clock))
        .run()
    )
    assert not report.passed
    assert "before the session ends" in report.failures[0].detail


def test_preflight_accepts_a_token_that_outlives_the_session() -> None:
    clock = SimClock(ist_at(2026, 8, 31, 9, 0))
    survives = TokenInfo(
        client_id="1",
        issued_at=ist_at(2026, 8, 31, 8, 40),
        expires_at=ist_at(2026, 9, 1, 8, 40),
        consumer_type="SELF",
        partner_id="",
    )
    assert (
        Preflight(clock=clock)
        .add(1, "token", check_token_survives_session(lambda: survives, clock))
        .run()
        .passed
    )


def test_preflight_says_when_the_holiday_list_is_empty() -> None:
    """PLAN.md open item 3: the branch is INERT. Say so, don't imply coverage."""
    _, detail = check_market_calendar(date(2026, 8, 31), ())()
    assert "EMPTY" in detail and "not checked" in detail


def test_preflight_refuses_a_weekend() -> None:
    passed, detail = check_market_calendar(date(2026, 8, 29), ())()
    assert not passed and "weekend" in detail


def test_assert_ready_raises_with_the_full_report() -> None:
    clock = SimClock(T0)
    pf = Preflight(clock=clock).add(2, "lot size", check_lot_size(lambda: 0, "NIFTY"))
    with pytest.raises(PreflightFailed, match="lot size"):
        pf.assert_ready()


# --- metrics --------------------------------------------------------------


def test_metrics_record_latency_quantiles() -> None:
    """PLAN.md Phase 5: "Latency histograms: tick->decision, decision->order"."""
    m = Metrics()
    for ms in (0.2, 0.4, 0.6, 0.9, 45.0):
        m.observe("tick_to_decision_ms", ms)
    snap = m.histogram("tick_to_decision_ms").snapshot()
    assert snap["count"] == 5
    assert snap["max_ms"] == 45.0
    assert snap["p50_ms"] is not None and snap["p50_ms"] <= 1.0
    assert snap["p99_ms"] == 50


def test_an_unobserved_histogram_reports_none_not_zero() -> None:
    """GUARDRAILS.md I4: "no measurements" is not "a mean of zero"."""
    m = Metrics()
    h = m.histogram("empty")
    assert h.mean_ms is None
    assert h.quantile(0.5) is None


def test_counters_start_at_a_real_zero() -> None:
    m = Metrics()
    assert m.counter("never_seen") == 0
    m.increment("refused.order_overlay_blocked")
    assert m.counter("refused.order_overlay_blocked") == 1


# --- the replay substrate -------------------------------------------------


def test_a_persisted_snapshot_round_trips(tmp_path: Path) -> None:
    """ARCHITECTURE.md section 6: snapshots + decisions ARE the replay substrate."""
    from datetime import date as _date

    from algoframework.core.contracts import OptionQuote

    quote = OptionQuote(
        security_id="46991",
        underlying="NIFTY",
        strike=24150.0,
        option_type="CE",
        expiry=_date(2026, 9, 1),
        ltp=140.9,
        prev_close=235.9,
        bid=140.9,
        ask=141.2,
        bid_qty=325,
        ask_qty=585,
        oi=5_194_410,
        oi_prev=750_295,
        volume=27_392_950,
        iv_broker=10.36,
        ts_exchange=None,
        ts_receive=T0,
    )
    snap = Snapshot(
        underlying="NIFTY",
        spot=24153.3,
        vix=14.1,
        chain={(24150.0, "CE"): quote},
        candles={},
        market_mode=MarketMode.NORMAL,
        ts=T0,
        source_caps=SourceCapabilities(name="t", granularity=None, fields={}),
    )
    payload, digest = serialise_snapshot(snap)
    restored = json.loads(zlib.decompress(payload))

    assert restored["spot"] == 24153.3
    assert restored["market_mode"] == "normal"
    leg = restored["chain"]["24150.0|CE"]
    assert leg["ltp"] == 140.9 and leg["oi"] == 5_194_410
    assert leg["ts_exchange"] is None, "F-084: the chain carries no exchange time"
    assert len(digest) == 64


def test_snapshot_hash_changes_when_the_snapshot_does() -> None:
    a, digest_a = serialise_snapshot(snapshot())
    b, digest_b = serialise_snapshot(snapshot(ts=T0 + timedelta(seconds=1)))
    assert digest_a != digest_b
    del a, b


def test_decision_log_persists_and_counts(tmp_path: Path) -> None:
    from algoframework.core.contracts import Decision, Verdict

    conn = connect(tmp_path / "t.db")
    conn.execute(
        "INSERT INTO sessions (session_id, trade_date, underlying, config_stamp, mode,"
        " started_at) VALUES ('s1','2026-08-31','NIFTY','e912ba6a','paper','x')"
    )
    log = DecisionLog(conn)
    snap = snapshot()
    log.persist_snapshot(snap, snapshot_id="snap1", session_id="s1", config_stamp="e912ba6a")
    log.persist_decision(
        Decision(
            verdict=Verdict.SKIP,
            side=None,
            instrument=None,
            size_lots=0,
            exit_plan=None,
            degraded_inputs=("pcr",),
            reasoning={"why": "flat"},
            config_stamp="e912ba6a",
        ),
        decision_id="d1",
        session_id="s1",
        snapshot_id="snap1",
        ts=T0,
    )
    assert log.count("s1") == 1
    assert log.verdict_counts("s1") == {"skip": 1}
    row = conn.execute("SELECT degraded_inputs, reasoning FROM decisions").fetchone()
    assert json.loads(row[0]) == ["pcr"]
    assert json.loads(row[1])["why"] == "flat"


def test_the_runbook_covers_every_required_procedure() -> None:
    """PLAN.md Phase 5: "Runbook covers start, stop, arm, disarm, kill,
    recover, EOD"."""
    runbook = (Path(__file__).resolve().parents[2] / "docs" / "RUNBOOK.md").read_text().lower()
    for procedure in ("start", "stop", "arm", "disarm", "kill", "recover", "end of day"):
        assert procedure in runbook, f"runbook does not cover {procedure!r}"
    # ...and it must name the gates rather than describing arming vaguely.
    assert "algoframework_execution_armed" in runbook
    assert "state/kill" in runbook
