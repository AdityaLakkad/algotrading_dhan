"""The both-sides signal log: one WIDE row per scan, CE and PE side by side."""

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
from algoframework.observability.both_sides_csv import COLUMNS, BothSidesCsvWriter

TS = ist_at(2026, 9, 25, 9, 26, 54)


def _snap() -> Snapshot:
    return Snapshot(
        underlying="NIFTY",
        spot=23083.25,
        vix=None,
        chain={},
        candles={},
        market_mode=MarketMode.NORMAL,
        ts=TS,
        source_caps=SourceCapabilities(name="t", granularity=None, fields={}),
    )


def _scores(base: int) -> dict[str, int]:
    return {f"d{i}": base + (i % 3) for i in range(1, 13)}


def _decision(**over: object) -> Decision:
    reasoning: dict[str, object] = {
        "verdict": "ENTER",
        "live": True,
        "lots": 1,
        "side": "CE",
        "tier": "T2",
        "regime": "B",
        "dte": 4,
        "pcr": 0.78,
        "vix_chg": 19.9,
        "atm_strike": 23100.0,
        "entry_ref": 112.35,
        "anti_traps": [],
        "scores_CE": _scores(1),
        "raw_CE": 18,
        "cluster_discount_CE": -1.0,
        "adj_CE": 17.0,
        "hard_skips_CE": [],
        "scores_PE": _scores(0),
        "raw_PE": 6,
        "cluster_discount_PE": 0,
        "adj_PE": 6.0,
        "hard_skips_PE": ["d3_illiquid"],
        "side_spread": 11.0,
        "spread_rule_fired": True,
    }
    reasoning.update(over)
    return Decision(
        verdict=Verdict.ENTER,
        side=None,
        instrument=None,
        size_lots=1,
        exit_plan=None,
        degraded_inputs=(),
        reasoning=reasoning,
        config_stamp="stamp01",
    )


def _read(path: Path) -> list[dict[str, str]]:
    with path.open(newline="") as fh:
        return list(csv.DictReader(fh))


def test_header_once_and_rows_append(tmp_path: Path) -> None:
    p = tmp_path / "both.csv"
    w = BothSidesCsvWriter(p)
    w.write(_snap(), _decision())
    w.write(_snap(), _decision())
    w.close()
    lines = p.read_text().splitlines()
    assert lines[0] == ",".join(COLUMNS)
    assert len(lines) == 3

    w2 = BothSidesCsvWriter(p)  # reopening must not re-write the header
    w2.write(_snap(), _decision())
    w2.close()
    assert len(p.read_text().splitlines()) == 4


def test_both_sides_are_on_the_same_row(tmp_path: Path) -> None:
    p = tmp_path / "b.csv"
    w = BothSidesCsvWriter(p)
    w.write(_snap(), _decision())
    w.close()
    row = _read(p)[0]

    assert row["ts_ist"] == "2026-09-25 09:26:54"
    assert row["spot"] == "23083.25"
    assert row["atm_strike"] == "23100"
    assert [row[f"ce_d{i}"] for i in range(1, 13)] == [
        str(_scores(1)[f"d{i}"]) for i in range(1, 13)
    ]
    assert [row[f"pe_d{i}"] for i in range(1, 13)] == [
        str(_scores(0)[f"d{i}"]) for i in range(1, 13)
    ]
    assert row["ce_raw"] == "18" and row["ce_cluster_disc"] == "-1" and row["ce_adj"] == "17"
    assert row["pe_raw"] == "6" and row["pe_adj"] == "6"
    assert row["ce_hard_skips"] == "" and row["pe_hard_skips"] == "d3_illiquid"
    assert row["chosen_side"] == "CE"
    assert row["entry_ref"] == "112.35"


def test_the_spread_and_whether_the_rule_fired(tmp_path: Path) -> None:
    p = tmp_path / "s.csv"
    w = BothSidesCsvWriter(p)
    w.write(_snap(), _decision())
    w.write(_snap(), _decision(side_spread=2.0, spread_rule_fired=False, verdict="SKIP"))
    w.close()
    rows = _read(p)
    assert rows[0]["spread"] == "11" and rows[0]["spread_rule_fired"] == "1"
    assert rows[1]["spread"] == "2" and rows[1]["spread_rule_fired"] == "0"
    assert rows[1]["verdict"] == "SKIP"


def test_a_strategy_that_scores_no_sides_still_gets_a_row(tmp_path: Path) -> None:
    p = tmp_path / "n.csv"
    w = BothSidesCsvWriter(p)
    w.write(
        _snap(),
        Decision(
            verdict=Verdict.SKIP,
            side=None,
            instrument=None,
            size_lots=0,
            exit_plan=None,
            degraded_inputs=(),
            reasoning={"reason": "no crossover"},
            config_stamp="s",
        ),
    )
    w.close()
    row = _read(p)[0]
    assert row["verdict"] == "SKIP"
    assert all(row[f"ce_d{i}"] == "" for i in range(1, 13))
    assert all(row[f"pe_d{i}"] == "" for i in range(1, 13))
    assert row["spread"] == "" and row["spread_rule_fired"] == "0"


def test_the_trade_leg_is_logged_beside_the_scored_atm(tmp_path: Path) -> None:
    """F-116: the row shows BOTH the ATM that was scored and the leg that
    would actually be bought."""
    p = tmp_path / "t.csv"
    w = BothSidesCsvWriter(p)
    w.write(
        _snap(),
        _decision(
            trade_leg={
                "strike": 23050.0,
                "side": "CE",
                "entry": 118.0,
                "atm_strike": 23100.0,
                "offset_steps": -1,
            }
        ),
    )
    w.write(_snap(), _decision(trade_leg_refused="no quote for 23050 CE"))
    w.close()
    rows = _read(p)
    assert rows[0]["atm_strike"] == "23100" and rows[0]["entry_ref"] == "112.35"
    assert rows[0]["trade_strike"] == "23050" and rows[0]["trade_entry"] == "118"
    assert rows[1]["trade_strike"] == "REFUSED"
