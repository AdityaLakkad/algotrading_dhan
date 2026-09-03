"""Instrument resolution, against a REAL saved payload.

WORKFLOW.md section 1: "Never write a schema from documentation alone." Every
assertion here runs against rows pulled from the live Dhan scrip master on
2026-08-26 -- see the fixture's PROVENANCE.md.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from algoframework.core.errors import InstrumentNotFoundError, ScripMasterError
from algoframework.data.scripmaster import ScripMaster

NEAR_EXPIRY = date(2026, 9, 1)


@pytest.fixture(scope="module")
def sm(request: pytest.FixtureRequest) -> ScripMaster:
    path = Path(request.config.rootpath) / (
        "tests/fixtures/scripmaster/dhan_scrip_master_nifty_20260826.csv"
    )
    return ScripMaster.from_csv(path)


def test_resolves_nifty_security_id_at_runtime(sm: ScripMaster) -> None:
    """PLAN.md Phase 0 acceptance. the strategy spec [VERIFY]: NIFTY 13."""
    assert sm.index("NIFTY").security_id == "13"


def test_resolves_india_vix(sm: ScripMaster) -> None:
    """VIX drives regime C's only live-reachable branch. Section 31 [VERIFY]: 21."""
    assert sm.index("INDIA VIX").security_id == "21"


def test_resolves_lot_size_at_runtime(sm: ScripMaster) -> None:
    """GUARDRAILS.md section 2 rule 3. It is 65 today; it was not always."""
    assert sm.lot_size("NIFTY") == 65


def test_options_resolve_despite_blank_symbol_name(sm: ScripMaster) -> None:
    """FINDINGS.md F-074: SM_SYMBOL_NAME is blank on every NSE index option.

    Resolving on it returns nothing, silently. This asserts we do not.
    """
    inst = sm.option("NIFTY", NEAR_EXPIRY, 24500.0, "CE")
    assert inst.underlying == "NIFTY"
    assert inst.option_type == "CE"
    assert inst.strike == 24500.0
    assert inst.lot_size == 65


def test_strike_step_is_derived_not_assumed(sm: ScripMaster) -> None:
    """GUARDRAILS.md section 2 rule 4. D2 counts "steps from ATM" in these units."""
    assert sm.strike_step("NIFTY", NEAR_EXPIRY) == 50.0


def test_expiries_are_ordered_and_plural(sm: ScripMaster) -> None:
    expiries = sm.expiries("NIFTY")
    assert expiries == tuple(sorted(expiries))
    assert NEAR_EXPIRY in expiries


def test_nearest_expiry_is_on_or_after_the_date(sm: ScripMaster) -> None:
    assert sm.nearest_expiry("NIFTY", date(2026, 8, 26)) == NEAR_EXPIRY
    assert sm.nearest_expiry("NIFTY", NEAR_EXPIRY) == NEAR_EXPIRY  # inclusive


def test_unknown_instrument_refuses_loudly(sm: ScripMaster) -> None:
    """WORKFLOW.md section 7: make failure loud, with a reason code."""
    with pytest.raises(InstrumentNotFoundError) as exc:
        sm.index("NOTANINDEX")
    assert exc.value.reason == "instrument_not_found"

    with pytest.raises(InstrumentNotFoundError):
        sm.option("NIFTY", NEAR_EXPIRY, 99999.0, "CE")

    with pytest.raises(InstrumentNotFoundError):
        sm.nearest_expiry("NIFTY", date(2030, 1, 1))


def test_missing_columns_refuse_rather_than_guess(tmp_path: Path) -> None:
    """A changed upstream layout must halt, not silently parse nothing."""
    bad = tmp_path / "sm.csv"
    bad.write_text("SEM_EXM_EXCH_ID,SEM_SEGMENT\nNSE,D\n")
    with pytest.raises(ScripMasterError, match="missing expected columns"):
        ScripMaster.from_csv(bad)


def test_missing_file_refuses(tmp_path: Path) -> None:
    with pytest.raises(ScripMasterError):
        ScripMaster.from_csv(tmp_path / "nope.csv")


def test_raw_tick_size_is_preserved(sm: ScripMaster) -> None:
    """FINDINGS.md F-071: tick units are unresolved, so the raw value survives."""
    rows = [r for r in sm._rows if r.trading_symbol == "NIFTY-Sep2026-24500-CE"]
    assert rows, "expected the fixture to contain this strike"
    assert rows[0].raw_tick_size == 5.0  # as written in the file
    assert rows[0].instrument.tick_size == 0.05  # normalised to rupees


def test_no_lot_size_is_hardcoded_anywhere(repo_root: Path) -> None:
    """PLAN.md Phase 0 acceptance.

    FINDINGS.md F-065: a numeric grep for 65/75 collides with band edges,
    thresholds and array indices all over the tree. This asserts PROVENANCE
    instead: lot size may only ever originate from the scrip master, so no
    module outside data/scripmaster.py may contain the literal alongside a
    lot-size identifier.
    """
    import ast

    offenders: list[str] = []
    for path in (repo_root / "algoframework").rglob("*.py"):
        if path.name == "scripmaster.py":
            continue
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            # lot_size = <int literal>  /  lot_size: int = <int literal>
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets, value = [node.target], node.value
            if value is None or not isinstance(value, ast.Constant):
                continue
            if not isinstance(value.value, int) or isinstance(value.value, bool):
                continue
            for t in targets:
                name = t.id if isinstance(t, ast.Name) else getattr(t, "attr", "")
                if "lot_size" in name or "lot_units" in name:
                    line = getattr(node, "lineno", 0)
                    offenders.append(f"{path.relative_to(repo_root)}:{line} {name}")

    assert offenders == [], "lot size must come from the scrip master: " + "; ".join(offenders)
