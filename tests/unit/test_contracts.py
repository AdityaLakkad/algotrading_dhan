"""Structural invariants carried by the contracts themselves."""

from __future__ import annotations

import dataclasses
from datetime import date

import pytest

from algoframework.core.clock import ist_at
from algoframework.core.contracts import (
    Decision,
    Instrument,
    OptionQuote,
    OrderRequest,
    Position,
    Snapshot,
    SourceCapabilities,
    Verdict,
)

INST = Instrument(
    security_id="47005",
    symbol="NIFTY-Sep2026-24500-CE",
    underlying="NIFTY",
    exchange_segment="NSE_D",
    instrument_type="OPTIDX",
    lot_size=65,
    tick_size=0.05,
    expiry=date(2026, 9, 1),
    strike=24500.0,
    option_type="CE",
)


def _quote(**kw: object) -> OptionQuote:
    base = dict(
        security_id="47005",
        underlying="NIFTY",
        strike=24500.0,
        option_type="CE",
        expiry=date(2026, 9, 1),
        ltp=110.5,
        prev_close=100.0,
        bid=110.0,
        ask=111.0,
        bid_qty=1500,
        ask_qty=1800,
        oi=1_200_000,
        oi_prev=1_140_000,
        volume=5_500_000,
        iv_broker=15.9,
        ts_exchange=ist_at(2026, 8, 26, 10, 15),
        ts_receive=ist_at(2026, 8, 26, 10, 15, 1),
    )
    base.update(kw)
    return OptionQuote(**base)  # type: ignore[arg-type]


# --- section 3.1 worked examples, verbatim from the manual ----------------


def test_option_quote_derived_properties_match_the_manual() -> None:
    q = _quote()
    assert q.ltp_change_pct == pytest.approx(10.50)  # (110.5-100)/100
    assert q.mid == pytest.approx(110.5)  # (110.0+111.0)/2
    assert q.spread_pct == pytest.approx(0.90, abs=0.005)  # 1.0/110.5
    assert q.ask_bid_ratio == pytest.approx(1.20)  # 1800/1500


def test_sentinels_are_out_of_band_not_zero() -> None:
    """ARCHITECTURE.md section 3.1: 999.0 fails every downstream threshold."""
    assert _quote(bid=0.0).spread_pct == 999.0
    assert _quote(ask=None).spread_pct == 999.0
    assert _quote(bid=112.0, ask=111.0).spread_pct == 999.0  # crossed book
    assert _quote(bid_qty=0).ask_bid_ratio == 999.0
    assert _quote(bid_qty=None).ask_bid_ratio == 999.0


def test_prev_close_guard_is_the_manual_s_named_case() -> None:
    assert _quote(prev_close=0.0).ltp_change_pct == 0.0
    assert _quote(prev_close=-5.0).ltp_change_pct == 0.0
    assert _quote(prev_close=None).ltp_change_pct == 0.0


def test_invalid_book_falls_back_to_ltp_for_mid() -> None:
    assert _quote(bid=0.0).mid == 110.5
    assert _quote(ask=0.0, ltp=99.0).mid == 99.0


# --- I10: an untagged order cannot be CONSTRUCTED -------------------------


def test_order_without_strategy_tag_cannot_be_constructed() -> None:
    """GUARDRAILS.md I10. SEBI algo ID. Enforcement by construction."""
    with pytest.raises(TypeError):
        OrderRequest(  # type: ignore[call-arg]
            instrument=INST,
            side="BUY",
            qty=65,
            order_type="MARKET",
            price=None,
            idempotency_key="k1",
        )
    with pytest.raises(ValueError, match="strategy_tag"):
        OrderRequest(
            instrument=INST,
            side="BUY",
            qty=65,
            order_type="MARKET",
            price=None,
            idempotency_key="k1",
            strategy_tag="   ",
        )


def test_there_is_no_default_strategy_tag() -> None:
    """A default would make the compliance gate skippable."""
    fields = {f.name: f for f in dataclasses.fields(OrderRequest)}
    tag = fields["strategy_tag"]
    assert tag.default is dataclasses.MISSING
    assert tag.default_factory is dataclasses.MISSING


# --- A3: market_mode is required -----------------------------------------


def test_snapshot_cannot_exist_without_a_market_mode() -> None:
    """ARCHITECTURE.md section 8, defect A3, closed structurally."""
    fields = {f.name: f for f in dataclasses.fields(Snapshot)}
    assert fields["market_mode"].default is dataclasses.MISSING
    with pytest.raises(TypeError):
        Snapshot(  # type: ignore[call-arg]
            underlying="NIFTY",
            spot=24330.0,
            vix=17.0,
            chain={},
            candles={},
            ts=ist_at(2026, 8, 26, 10, 15),
            source_caps=SourceCapabilities(name="t", granularity=None, fields={}),
        )


# --- frozen everywhere ----------------------------------------------------


@pytest.mark.parametrize(
    "cls", [Instrument, OptionQuote, Snapshot, Decision, OrderRequest, Position]
)
def test_contracts_are_frozen(cls: type) -> None:
    """ "Immutability removes an entire class of 'who mutated this' bugs"."""
    assert cls.__dataclass_params__.frozen is True  # type: ignore[attr-defined]


def test_frozen_is_actually_enforced() -> None:
    q = _quote()
    with pytest.raises(dataclasses.FrozenInstanceError):
        q.ltp = 999.0  # type: ignore[misc]


# --- live_eligible defaults to False and cannot be smuggled onto a SKIP ---


def test_live_eligible_defaults_false() -> None:
    """GUARDRAILS.md section 3: promoted only when every gate passes."""
    d = Decision(
        verdict=Verdict.SKIP,
        side=None,
        instrument=None,
        size_lots=0,
        exit_plan=None,
        degraded_inputs=(),
        reasoning={},
        config_stamp="abc12345",
    )
    assert d.live_eligible is False


def test_non_enter_card_cannot_be_live_eligible() -> None:
    with pytest.raises(ValueError, match="ENTER"):
        Decision(
            verdict=Verdict.WATCH,
            side=None,
            instrument=None,
            size_lots=1,
            exit_plan=None,
            degraded_inputs=(),
            reasoning={},
            config_stamp="abc12345",
            live_eligible=True,
        )


def test_instrument_refuses_a_nonpositive_lot_size() -> None:
    """A zero lot size would silently zero every risk calculation."""
    with pytest.raises(ValueError, match="lot_size"):
        dataclasses.replace(INST, lot_size=0)
