"""The standard feature set, computed from a real snapshot."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from algoframework.core.clock import ist_at
from algoframework.core.contracts import MarketMode, Snapshot, SourceCapabilities
from algoframework.data.normalize import normalize_chain
from algoframework.features.standard import build_engine, inputs_for

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "dhan"
TS = ist_at(2026, 8, 27, 12, 5)


@pytest.fixture(scope="module")
def snap() -> Snapshot:
    chain = normalize_chain(
        json.loads((FIXTURES / "chain_nifty_20260901.json").read_text()),
        underlying="NIFTY",
        expiry=date(2026, 9, 1),
        ts_receive=TS,
    )
    return Snapshot(
        underlying="NIFTY",
        spot=chain.spot,
        vix=14.0,
        chain=chain.quotes,
        candles={},
        market_mode=MarketMode.NORMAL,
        ts=TS,
        source_caps=SourceCapabilities(name="t", granularity=None, fields={}),
    )


def test_every_snapshot_only_feature_computes(snap: Snapshot) -> None:
    frame = build_engine().compute(inputs_for(snap, y_close=24185.0))
    for name in ("atm_strike", "spot_move_pct", "pcr", "max_pain", "straddle"):
        assert frame.has(name), f"{name} unavailable: {frame.unavailable.get(name)}"
    assert frame["atm_strike"] == 24150.0
    assert frame["spot_move_pct"] == pytest.approx(-0.1310, abs=0.001)


def test_a_missing_input_names_the_feature_rather_than_zeroing_it(snap: Snapshot) -> None:
    """ARCHITECTURE.md section 4: degraded inputs are NAMED."""
    frame = build_engine().compute(inputs_for(snap, y_close=None))
    assert not frame.has("spot_move_pct")
    assert "spot_move_pct" in frame.degraded_inputs
    assert "y_close" in frame.unavailable["spot_move_pct"]
    # ...and the rest still computes.
    assert frame.has("pcr") and frame.has("atm_strike")


def test_every_spec_cites_a_source() -> None:
    """A feature nobody can trace to a document is a feature nobody can defend."""
    for spec in build_engine().specs():
        assert spec.source.strip(), f"{spec.name} has no source citation"
        assert spec.degrades.strip(), f"{spec.name} does not say what degrades"
