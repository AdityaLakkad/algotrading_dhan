"""The signal CSV log (STRATEGY.md Part 5). One row per scan, written to a file."""

from __future__ import annotations

import csv
from pathlib import Path

from algoframework.core.clock import ist_at
from algoframework.core.contracts import (
    Decision,
    MarketMode,
    Snapshot,
    SourceCapabilities,
    Verdict,
)
from algoframework.observability.signal_csv import COLUMNS, SignalCsvWriter

TS = ist_at(2026, 9, 4, 9, 18, 5)


def _snap() -> Snapshot:
    return Snapshot(
        underlying="NIFTY",
        spot=23923.2,
        vix=None,
        chain={},
        candles={},
        market_mode=MarketMode.NORMAL,
        ts=TS,
        source_caps=SourceCapabilities(name="t", granularity=None, fields={}),
    )


def _watch_decision() -> Decision:
    """A card shaped like IOF's reasoning: WATCH after AT4 + AT6."""
    reasoning = {
        "verdict": "WATCH",
        "live": False,
        "lots": 0,
        "side": "CE",
        "tier": "T2",
        "regime": "B",
        "gate": None,
        "anti_traps": ["AT4", "AT6"],
        "risk_flags": [],
        "dte": 4,
        "pcr": 0.68,
        "vix_chg": -4.57,
        "chosen_scores": {
            "d1": 3,
            "d2": 4,
            "d3": 3,
            "d4": 1,
            "d5": 3,
            "d6": 1,
            "d7": 3,
            "d8": 3,
            "d9": 1,
            "d10": 2,
            "d11": 1,
            "d12": 0,
        },
        "raw_score": 25,
        "cluster_discount": -1.0,
        "adj": 24.0,
        "weighted_adj": 24.0,
        "adj_CE": 24.0,
        "adj_PE": 8.0,
    }
    return Decision(
        verdict=Verdict.WATCH,
        side=None,
        instrument=None,
        size_lots=0,
        exit_plan=None,
        degraded_inputs=(),
        reasoning=reasoning,
        config_stamp="stamp01",
    )


def _read(path: Path) -> list[dict[str, str]]:
    with path.open(newline="") as fh:
        return list(csv.DictReader(fh))


def test_header_is_written_once_and_rows_append(tmp_path: Path) -> None:
    p = tmp_path / "signals.csv"
    w = SignalCsvWriter(p)
    w.write(_snap(), _watch_decision())
    w.write(_snap(), _watch_decision())
    w.close()

    lines = p.read_text().splitlines()
    assert lines[0] == ",".join(COLUMNS)
    assert len(lines) == 3  # header + 2 rows

    # A second writer on the same file must NOT re-write the header.
    w2 = SignalCsvWriter(p)
    w2.write(_snap(), _watch_decision())
    w2.close()
    assert len(p.read_text().splitlines()) == 4


def test_row_matches_the_requested_shape(tmp_path: Path) -> None:
    p = tmp_path / "s.csv"
    w = SignalCsvWriter(p)
    w.write(_snap(), _watch_decision())
    w.close()

    row = _read(p)[0]
    assert row["ts_ist"] == "2026-09-04 09:18:05"
    assert row["index"] == "NIFTY"
    assert row["spot"] == "23923.2"
    assert row["dte"] == "4"
    assert row["regime"] == "B"
    assert row["vix_chg"] == "-4.57"
    assert row["pcr"] == "0.68"
    assert row["chosen_side"] == "CE"
    assert row["tier"] == "T2"
    assert [row[f"d{i}"] for i in range(1, 13)] == [
        "3",
        "4",
        "3",
        "1",
        "3",
        "1",
        "3",
        "3",
        "1",
        "2",
        "1",
        "0",
    ]
    assert row["raw"] == "25"
    assert row["cluster_disc"] == "-1"  # STRATEGY.md logs the discount negative
    assert row["adj"] == "24"
    assert row["weighted_adj"] == "24"
    assert row["ce_adj"] == "24" and row["pe_adj"] == "8"
    assert row["verdict"] == "WATCH"
    assert row["anti_traps"] == "at4+at6"
    assert row["live"] == "0"
    assert row["lots"] == "0"
    assert row["decision"] == "WATCH"
    assert "AT4 wait_no_follow_through: ENTER->WATCH" in row["reasons"]
    assert "AT6 kinetic_fail: LOG-ONLY" in row["reasons"]
    assert " | " in row["reasons"]


def test_human_decision_column() -> None:
    from algoframework.observability.signal_csv import _human_decision

    assert _human_decision("ENTER", True, None) == "TAKE"
    assert _human_decision("ENTER", False, None) == "LOG-ONLY"
    assert _human_decision("WATCH", False, None) == "WATCH"
    assert _human_decision("SKIP", False, None) == "SKIP"
    assert _human_decision("SIT_OUT", False, "regime_c_crush") == "SIT-OUT"


def test_a_gated_card_reports_the_gate_in_reasons(tmp_path: Path) -> None:
    p = tmp_path / "g.csv"
    w = SignalCsvWriter(p)
    d = Decision(
        verdict=Verdict.SIT_OUT,
        side=None,
        instrument=None,
        size_lots=0,
        exit_plan=None,
        degraded_inputs=(),
        reasoning={
            "verdict": "SIT_OUT",
            "live": False,
            "lots": 0,
            "gate": "regime_c_crush",
            "regime": "C",
            "anti_traps": [],
        },
        config_stamp="s",
    )
    w.write(_snap(), d)
    w.close()
    row = _read(p)[0]
    assert row["decision"] == "SIT-OUT"
    assert row["reasons"] == "Regime C crush veto: SIT-OUT"
    assert all(row[f"d{i}"] == "" for i in range(1, 13))  # no scoring on a veto


def test_a_non_iof_strategy_still_gets_a_row(tmp_path: Path) -> None:
    """sma_crossover has no dimension scores -- those columns are just blank."""
    p = tmp_path / "n.csv"
    w = SignalCsvWriter(p)
    d = Decision(
        verdict=Verdict.SKIP,
        side=None,
        instrument=None,
        size_lots=0,
        exit_plan=None,
        degraded_inputs=("sma_fast",),
        reasoning={"reason": "no crossover", "bucket": "2026-09-04T09:15"},
        config_stamp="s",
    )
    w.write(_snap(), d)
    w.close()
    row = _read(p)[0]
    assert row["verdict"] == "SKIP"
    assert row["decision"] == "SKIP"
    assert row["d1"] == "" and row["adj"] == ""
