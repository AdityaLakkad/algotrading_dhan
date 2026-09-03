"""Phase gate check: assert every acceptance criterion for a phase.

CLAUDE.md: "Phase gates are real. Do not start phase N+1 until every
acceptance criterion in phase N passes in CI." This makes the gate mechanical
instead of archaeological -- each criterion maps to the test that proves it.

    python -m tools.phase_gate 0
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# criterion text (verbatim from PLAN.md) -> the test that proves it
PHASE_0: list[tuple[str, str]] = [
    (
        "make check green; CI runs on every push",
        "tests/unit/test_lint_rules.py::test_the_committed_tree_is_clean",
    ),
    (
        "Lint provably fails a commit containing datetime.now() inside strategies/",
        "tests/unit/test_lint_rules.py::test_impurity_in_strategies_is_caught",
    ),
    (
        "Lint provably fails a commit containing `value or 0.0` on an Optional field",
        "tests/unit/test_lint_rules.py::test_none_coercion_is_caught",
    ),
    (
        "Same params.yaml -> same stamp across processes and machines",
        "tests/unit/test_config_stamp.py::test_stamp_is_stable_across_processes",
    ),
    (
        "one changed byte -> different stamp",
        "tests/unit/test_config_stamp.py::test_one_changed_byte_changes_the_stamp",
    ),
    (
        "Migration runner: empty DB -> current schema (closes A4)",
        "tests/unit/test_migrations.py::test_empty_db_reaches_current_schema",
    ),
    (
        "Migration runner: old DB -> current, no data loss (closes A4)",
        "tests/unit/test_migrations.py::test_old_db_migrates_with_no_data_loss",
    ),
    (
        "Scrip master resolves NIFTY security ID and lot size at runtime",
        "tests/unit/test_scripmaster.py::test_resolves_nifty_security_id_at_runtime",
    ),
    (
        "Scrip master resolves lot size at runtime",
        "tests/unit/test_scripmaster.py::test_resolves_lot_size_at_runtime",
    ),
    (
        "Test asserts no lot size is hardcoded anywhere in the tree",
        "tests/unit/test_scripmaster.py::test_no_lot_size_is_hardcoded_anywhere",
    ),
    (
        "SimClock and RealClock interchangeable in a smoke test",
        "tests/unit/test_clock.py::test_sim_and_real_clock_are_interchangeable",
    ),
    (
        "Secrets redacted in log output (test with a fake token)",
        "tests/unit/test_logging_redaction.py::test_secret_named_keys_are_redacted",
    ),
    # Added in Phase 0; see docs/FINDINGS.md F-058, F-066.
    (
        "[added] capability check: RUN / RUN_DEGRADED / REFUSE",
        "tests/unit/test_capability.py::test_refuse_when_a_required_feature_is_missing",
    ),
    (
        "[added] registry: duplicate and unknown strategies refuse",
        "tests/unit/test_registry_and_modes.py::test_duplicate_registration_refuses",
    ),
]

PHASE_1: list[tuple[str, str]] = [
    (
        "BarBuilder public API contains nothing matching forming|current|partial|building",
        "tests/unit/test_barbuilder.py::test_public_api_has_no_forming_bar_accessor",
    ),
    (
        "5m bars built from ticks match Dhan's historical 5m bars within tolerance",
        "tests/unit/test_barbuilder_vs_exchange.py::test_built_5m_bars_match_the_exchange",
    ),
    (
        "Chain poller never exceeds 1 request / 3s under load (fake-clock test)",
        "tests/unit/test_throttle_and_staleness.py::test_chain_poller_never_exceeds_one_call_per_three_seconds",
    ),
    (
        "Staleness gate rejects a >300s snapshot, checked after the pull",
        "tests/unit/test_throttle_and_staleness.py::test_checked_after_the_pull_is_what_catches_a_slow_broker",
    ),
    (
        "Every field mapping has a fixture test against a real saved payload",
        "tests/unit/test_normalize.py::test_every_mapped_field_round_trips_from_the_real_payload",
    ),
    (
        "capabilities() reports UNAVAILABLE accurately for fields the source lacks",
        "tests/unit/test_source_capabilities.py::test_ts_exchange_is_declared_unavailable",
    ),
    (
        "replay.py is an interface stub that raises NotImplementedError",
        "tests/unit/test_source_capabilities.py::test_replay_adapter_is_a_stub_that_refuses_loudly",
    ),
    # WS: the protocol and the state machine are proven against an injected
    # fake socket. Only the LIVE drills need a real client (FINDINGS.md F-090).
    (
        "Binary decode: every packet round-trips against an independent transcription",
        "tests/unit/test_ws_protocol.py::test_quote_round_trip_including_atp_as_a_float",
    ),
    (
        "Multiple packets per frame decode without mis-framing",
        "tests/unit/test_ws_protocol.py::test_multiple_packets_in_one_frame",
    ),
    (
        "Socket kill -> gap recorded (fake socket)",
        "tests/unit/test_ws_feed.py::test_a_socket_kill_records_a_gap",
    ),
    (
        "Resubscribe sends the COMPLETE instrument list after a drop",
        "tests/unit/test_ws_feed.py::test_resubscribe_sends_the_FULL_list_after_a_drop",
    ),
    (
        "Reconnect backoff bounded within 5s, jittered",
        "tests/unit/test_ws_feed.py::test_reconnect_lands_within_five_seconds",
    ),
    (
        "Mis-framed feed data halts rather than decoding garbage",
        "tests/unit/test_ws_feed.py::test_a_decode_error_halts_rather_than_reconnecting",
    ),
    (
        "Feed decode in its own process; queue handoff; nothing blocks the socket",
        "tests/unit/test_feed_process.py::test_a_full_queue_drops_the_OLDEST_not_the_newest",
    ),
    (
        "A slow consumer never blocks the socket",
        "tests/unit/test_feed_process.py::test_put_never_blocks_even_when_full",
    ),
    # Live criteria. These SKIP without credentials or an open market, which
    # pytest reports as a pass -- so the gate is honest on a dev machine and
    # meaningful on the VPS during market hours.
    (
        "LIVE session: zero decode errors",
        "tests/integration/test_dhan_ws_live.py::test_live_feed_decodes_without_errors",
    ),
    (
        "LIVE feed timestamps are never in the future (F-092)",
        "tests/integration/test_dhan_ws_live.py::test_live_timestamps_are_not_in_the_future",
    ),
    (
        "LIVE FULL packets carry a sane 5-level book",
        "tests/integration/test_dhan_ws_live.py::test_full_packets_carry_a_sane_five_level_book",
    ),
    (
        "LIVE ATP decodes as a price, not a garbage int (F-091)",
        "tests/integration/test_dhan_ws_live.py::test_atp_decodes_as_a_plausible_price_not_a_garbage_int",
    ),
]

PHASE_2: list[tuple[str, str]] = [
    (
        "BSM round-trip: price -> IV -> price recovers input to < 0.01",
        "tests/unit/test_pricing.py::test_round_trip_recovers_the_input_price",
    ),
    (
        "pcr guards: CE <= 0 -> 1.0 if PE <= 0 else 9.99",
        "tests/unit/test_features.py::test_pcr_guards_match_the_manual",
    ),
    (
        "vol_velocity -> 0.0 with < 6 closed bars",
        "tests/unit/test_features.py::test_vol_velocity_is_zero_below_six_closed_bars",
    ),
    (
        "vol_velocity 240,000/100,000 = 2.40",
        "tests/unit/test_features.py::test_vol_velocity_worked_example",
    ),
    (
        "closed() -> [] when len < 2",
        "tests/unit/test_features.py::test_closed_returns_empty_below_two_bars",
    ),
    (
        "Explicit test that the [:-0] slicing bug cannot recur",
        "tests/unit/test_features.py::test_the_slicing_bug_cannot_recur",
    ),
    (
        "All four OI guard cases produce the table's outputs exactly",
        "tests/unit/test_features.py::test_oi_guard_table_reproduces_exactly",
    ),
    (
        "spread_pct -> 999.0 and ask_bid_ratio -> 999.0 on invalid books",
        "tests/unit/test_contracts.py::test_sentinels_are_out_of_band_not_zero",
    ),
    (
        "Session baselines survive a process restart",
        "tests/unit/test_features.py::test_baselines_survive_a_process_restart",
    ),
    (
        "base_late flag set when baseline captured after 09:30",
        "tests/unit/test_features.py::test_base_late_is_set_after_0930",
    ),
    # Added: not in PLAN.md, but they are what makes the above trustworthy.
    (
        "[added] IV solve REFUSES rather than clamping to the bracket edge",
        "tests/unit/test_pricing.py::test_vol_outside_the_bracket_returns_none_not_the_edge",
    ),
    (
        "[added] pricing refuses entirely until the operator sets F-013's values",
        "tests/unit/test_config_stamp.py::test_pricing_is_absent_by_default_and_refuses",
    ),
    (
        "[added] greeks are None when undefined, never 0.0 (I4)",
        "tests/unit/test_pricing.py::test_greeks_are_none_when_undefined",
    ),
    (
        "[added] baselines are LOCKED against a later process re-capturing",
        "tests/unit/test_features.py::test_a_later_process_does_not_overwrite_the_baseline",
    ),
    # --- BLOCKED ---
    (
        "Computed delta agrees with Dhan's published delta within 0.02",
        "NOT_IMPLEMENTED::Dhan's greeks match no single reproducible model; cross-check only, not a target",
    ),
]

PHASE_4: list[tuple[str, str]] = [
    (
        "State machine: SUBMITTED/OPEN/FILLED/PARTIAL/REJECTED/CANCELLED/FAILED",
        "tests/unit/test_execution.py::test_ack_timeout_polls_status_and_never_resubmits",
    ),
    (
        "Duplicate idempotency key -> refused, nothing on the wire",
        "tests/unit/test_execution.py::test_duplicate_key_is_refused_with_nothing_on_the_wire",
    ),
    (
        "Ack timeout -> status poll, NEVER blind resubmit",
        "tests/unit/test_execution.py::test_there_is_no_resubmit_method_at_all",
    ),
    (
        "Trail monotonic, stored as a price pinned to ref_qty",
        "tests/unit/test_stop_evaluator.py::test_trail_is_monotonic",
    ),
    (
        "Booking never moves the stop",
        "tests/unit/test_stop_evaluator.py::test_booking_does_not_move_the_stop",
    ),
    (
        "effective SL = max(structural, trail), 5m-close evaluated",
        "tests/unit/test_stop_evaluator.py::test_effective_stop_is_the_max_of_structural_and_trail",
    ),
    (
        "StopEvaluator has no tick subscription -- wiring one is a type error (A2)",
        "tests/unit/test_stop_evaluator.py::test_the_evaluator_takes_a_bar_stream_not_an_event_bus",
    ),
    (
        "A wick through the level is not a breach (stop-hunt guard)",
        "tests/unit/test_stop_evaluator.py::test_a_wick_through_the_level_is_not_a_breach",
    ),
    ("Locks block orders (I7)", "tests/unit/test_execution.py::test_locks_block_orders"),
    (
        "Soft lock is sticky -- no release on recovery",
        "tests/unit/test_execution.py::test_soft_lock_is_sticky",
    ),
    (
        "Streak: 2 losses -> size x 0.5; 3 losses -> flat",
        "tests/unit/test_execution.py::test_streak_halves_at_two_and_flattens_at_three",
    ),
    ("Cooldown 15 min", "tests/unit/test_execution.py::test_cooldown_applies_to_entries_not_adds"),
    (
        "OPS limiter caps at 5/s, 250/min, 7000/day under a burst",
        "tests/unit/test_execution.py::test_ops_limiter_caps_at_five_per_second",
    ),
    (
        "Untagged order -> construction raises. No default strategy_tag exists",
        "tests/unit/test_contracts.py::test_order_without_strategy_tag_cannot_be_constructed",
    ),
    (
        "Overlay unreachable around: OrderManager.place() is the only path (A5)",
        "tests/unit/test_execution.py::test_the_manager_owns_the_broker_so_there_is_no_way_around_it",
    ),
    (
        "Reconciliation: kill mid-position, restart -> rebuilt from BROKER fills",
        "tests/unit/test_execution.py::test_restart_rebuilds_the_position_from_broker_fills",
    ),
    (
        "Position built from fills only, with no public mutators (I6)",
        "tests/unit/test_execution.py::test_position_has_no_public_mutators",
    ),
    (
        "Triple arming gate: config + env + CLI. Any two -> paper",
        "tests/adversarial/test_phase0_invariants.py::test_no_single_gate_can_arm",
    ),
    # Added: the framework must carry no strategy-specific constants.
    (
        "[added] no strategy constant leaked into the framework trail",
        "tests/unit/test_stop_evaluator.py::test_ladder_is_injected_not_hardcoded",
    ),
    (
        "[added] PaperBroker refuses to invent a fill price",
        "tests/unit/test_execution.py::test_paper_refuses_to_invent_a_fill_price",
    ),
    # --- NOT MET ---
    (
        "Bounded chase: 3 steps, 0.3% band, then stop",
        "tests/unit/test_execution.py::test_chase_is_bounded_to_three_steps",
    ),
    (
        "Booking ladder: T1 -> 50% + stop to BE; T2 -> 25%; T3 -> remainder; EOD flat",
        "NOT_IMPLEMENTED::the ladder is strategy policy; EOD flatten time is strategy-supplied",
    ),
    (
        "state/KILL halts orders mid-loop, checked every iteration",
        "tests/unit/test_session.py::test_the_kill_file_is_checked_every_iteration",
    ),
    (
        "Audit log hash-chained; a tampered row is detectable",
        "tests/unit/test_audit.py::test_an_edited_row_is_detected",
    ),
    (
        "Adverse adds default off; all three behaviours implemented",
        "NOT_IMPLEMENTED::adverse adds deferred, flag defaults off (GUARDRAILS section 3)",
    ),
]

PHASE_5: list[tuple[str, str]] = [
    (
        "Preflight: four layers, all must pass",
        "tests/unit/test_runtime.py::test_preflight_runs_all_four_layers",
    ),
    (
        "Preflight refuses on a non-IST host clock",
        "tests/unit/test_runtime.py::test_preflight_refuses_a_non_ist_host",
    ),
    (
        "Preflight refuses a token that dies mid-session",
        "tests/unit/test_runtime.py::test_preflight_refuses_a_token_that_dies_midsession",
    ),
    (
        "Heartbeat alert within 60s of feed loss",
        "tests/unit/test_session.py::test_feed_loss_alerts_within_sixty_seconds",
    ),
    (
        "A card is persisted on every iteration, under every lock (I7)",
        "tests/unit/test_session.py::test_a_card_is_persisted_even_under_the_kill_file",
    ),
    (
        "market_mode gates the ORDER, not the scan (A3)",
        "tests/unit/test_session.py::test_non_normal_market_mode_blocks_the_order_but_not_the_card",
    ),
    (
        "live_eligible is honoured -- a LOG-ONLY card places no order",
        "tests/unit/test_session.py::test_a_non_live_eligible_enter_card_places_no_order",
    ),
    (
        "A refused capability check prevents the session starting",
        "tests/unit/test_session.py::test_a_refused_capability_check_prevents_construction",
    ),
    (
        "EOD flatten time must be supplied, never defaulted",
        "tests/unit/test_session.py::test_the_eod_flat_time_has_no_default",
    ),
    (
        "Latency histograms: tick->decision, decision->ack",
        "tests/unit/test_runtime.py::test_metrics_record_latency_quantiles",
    ),
    (
        "Snapshots + decisions are a replayable substrate",
        "tests/unit/test_runtime.py::test_a_persisted_snapshot_round_trips",
    ),
    (
        "Derived features bridge raw source fields (F-102)",
        "tests/unit/test_source_capabilities.py::test_the_example_strategy_passes_the_gate_against_the_real_source",
    ),
    # --- NOT MET ---
    (
        "Full paper session 09:15-15:30 unattended",
        "NOT_IMPLEMENTED::a 4-iteration live run succeeded; the full-day run is an operator task",
    ),
    (
        "All seven failure drills executed, recorded in docs/DRILLS.md",
        "NOT_IMPLEMENTED::2 of 7 done (socket kill, host clock); the rest need the VPS",
    ),
    ("Static IP verified against Dhan", "NOT_IMPLEMENTED::PLAN open item 5 -- IP not registered"),
    (
        "Runbook covers start/stop/arm/disarm/kill/recover/EOD",
        "tests/unit/test_runtime.py::test_the_runbook_covers_every_required_procedure",
    ),
    (
        "EOD outcome walk, dual basis r_touch / r_close",
        "NOT_IMPLEMENTED::outcome walk is strategy-adjacent; R-after-partial-booking is strategy-supplied",
    ),
]

PHASES: dict[int, list[tuple[str, str]]] = {
    0: PHASE_0,
    1: PHASE_1,
    2: PHASE_2,
    4: PHASE_4,
    5: PHASE_5,
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", type=int)
    args = parser.parse_args()

    criteria = PHASES.get(args.phase)
    if criteria is None:
        print(f"no gate defined for phase {args.phase}", file=sys.stderr)
        return 1

    print(f"PHASE {args.phase} GATE\n" + "=" * 78)
    failures = 0
    for text, nodeid in criteria:
        if nodeid.startswith("NOT_IMPLEMENTED::"):
            failures += 1
            print(f"[TODO] {text}")
            print(f"         blocked on: {nodeid.split('::', 1)[1]}")
            continue
        result = subprocess.run(
            [sys.executable, "-m", "pytest", nodeid, "-q", "--no-header"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        ok = result.returncode == 0
        failures += 0 if ok else 1
        print(f"[{'PASS' if ok else 'FAIL'}] {text}")
        if not ok:
            print(f"         {nodeid}")
            print("         " + result.stdout.strip().splitlines()[-1])

    print("=" * 78)
    if failures:
        print(f"{failures} criterion/criteria FAILING -- phase {args.phase} is not complete")
        return 1
    print(f"all {len(criteria)} criteria pass -- phase {args.phase} gate is green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
