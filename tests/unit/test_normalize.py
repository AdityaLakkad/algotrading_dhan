"""Field mappings, tested against REAL saved payloads.

PLAN.md Phase 1 acceptance: "Every field mapping has a fixture test against a
real saved payload." The fixtures were pulled mid-session on 2026-08-27; see
tests/fixtures/dhan/PROVENANCE.md.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from algoframework.core.clock import IST, ist_at
from algoframework.core.errors import DataError
from algoframework.data.normalize import (
    CHAIN_FIELD_MAP,
    NormalizedChain,
    normalize_candles,
    normalize_chain,
    normalize_expiries,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "dhan"
EXPIRY = date(2026, 9, 1)
TS = ist_at(2026, 8, 27, 12, 5)


@pytest.fixture(scope="module")
def raw_chain() -> dict[str, Any]:
    payload: dict[str, Any] = json.loads((FIXTURES / "chain_nifty_20260901.json").read_text())
    return payload


@pytest.fixture(scope="module")
def chain(raw_chain: dict[str, Any]) -> NormalizedChain:
    return normalize_chain(raw_chain, underlying="NIFTY", expiry=EXPIRY, ts_receive=TS)


# --- every mapped field, against the real ATM leg ------------------------


def test_every_mapped_field_round_trips_from_the_real_payload(
    raw_chain: dict[str, Any], chain: NormalizedChain
) -> None:
    """Each entry in CHAIN_FIELD_MAP is exercised against the live ATM CE."""
    leg = raw_chain["data"]["oc"]["24150.000000"]["ce"]
    q = chain.quotes[(24150.0, "CE")]

    assert q.ltp == leg["last_price"] == 140.9
    assert q.prev_close == leg["previous_close_price"] == 235.9
    assert q.bid == leg["top_bid_price"] == 140.9
    assert q.ask == leg["top_ask_price"] == 141.2
    assert q.bid_qty == leg["top_bid_quantity"] == 325
    assert q.ask_qty == leg["top_ask_quantity"] == 585
    assert q.oi == leg["oi"] == 5_194_410
    assert q.oi_prev == leg["previous_oi"] == 750_295
    assert q.volume == leg["volume"] == 27_392_950
    assert q.iv_broker == leg["implied_volatility"]
    # int in the chain, str in the scrip master. FINDINGS.md F-088.
    assert q.security_id == "46991" and isinstance(q.security_id, str)


def test_field_map_covers_what_the_payload_offers(raw_chain: dict[str, Any]) -> None:
    """Guards against a mapping quietly falling out of the dict."""
    leg_keys = set(raw_chain["data"]["oc"]["24150.000000"]["ce"])
    mapped = set(CHAIN_FIELD_MAP.values())
    unmapped = leg_keys - mapped - {"greeks", "average_price", "previous_volume"}
    assert unmapped == set(), f"payload fields with no mapping: {sorted(unmapped)}"


def test_spot_and_expiry_are_carried(chain: NormalizedChain) -> None:
    assert chain.spot == 24153.3
    assert all(q.expiry == EXPIRY for q in chain.quotes.values())
    assert all(q.underlying == "NIFTY" for q in chain.quotes.values())


# --- F-084: no exchange timestamp anywhere -------------------------------


def test_chain_quotes_carry_no_exchange_timestamp(raw_chain: dict[str, Any], chain) -> None:  # type: ignore[no-untyped-def]
    """FINDINGS.md F-084. The payload has none, so we must not invent one."""
    assert set(raw_chain["data"]) == {"last_price", "oc"}
    assert all(q.ts_exchange is None for q in chain.quotes.values())
    assert all(q.ts_receive == TS for q in chain.quotes.values())


# --- F-085: zero is absence for prices, and real for OI ------------------


def test_untraded_legs_are_dropped_not_zeroed(raw_chain: dict[str, Any], chain) -> None:  # type: ignore[no-untyped-def]
    """FINDINGS.md F-085: 252 of 462 legs have last_price == 0."""
    raw_legs = sum(
        1 for node in raw_chain["data"]["oc"].values() for side in ("ce", "pe") if node.get(side)
    )
    zero_ltp = sum(
        1
        for node in raw_chain["data"]["oc"].values()
        for side in ("ce", "pe")
        if (node.get(side) or {}).get("last_price") == 0
    )
    assert raw_legs == 462 and zero_ltp == 252
    assert len(chain.quotes) == raw_legs - zero_ltp == 210
    assert all(q.ltp > 0 for q in chain.quotes.values())


def test_a_zero_price_would_have_fabricated_minus_100_percent() -> None:
    """The specific damage F-085 describes, demonstrated."""
    payload = {
        "status": "success",
        "data": {
            "last_price": 24000.0,
            "oc": {
                "24000.000000": {
                    "ce": {
                        "last_price": 0,  # did not trade today
                        "previous_close_price": 50.0,  # but traded yesterday
                        "oi": 100,
                        "previous_oi": 100,
                        "volume": 0,
                        "security_id": 1,
                        "implied_volatility": 0,
                        "top_bid_price": 0,
                        "top_ask_price": 0,
                        "top_bid_quantity": 0,
                        "top_ask_quantity": 0,
                    }
                }
            },
        },
    }
    with pytest.raises(DataError, match="no tradeable legs"):
        normalize_chain(payload, underlying="NIFTY", expiry=EXPIRY, ts_receive=TS)


def test_zero_open_interest_is_preserved_not_nulled(chain: NormalizedChain) -> None:
    """the strategy spec branches on a ZERO base, so 0 must survive."""
    zero_prev = [q for q in chain.quotes.values() if q.oi_prev == 0]
    assert zero_prev, "expected some legs with a genuinely zero previous OI"
    assert all(q.oi_prev is not None for q in zero_prev)


# --- greeks stay off the quote -------------------------------------------


def test_broker_greeks_are_not_on_the_quote(chain: NormalizedChain) -> None:
    """GUARDRAILS.md section 2 rule 11, enforced by object shape."""
    q = chain.quotes[(24150.0, "CE")]
    assert not hasattr(q, "delta")
    assert not hasattr(q, "greeks")
    g = chain.greeks[(24150.0, "CE")]
    assert g.delta == pytest.approx(0.55199)
    assert g.vega == pytest.approx(11.59697)


# --- malformed payloads refuse loudly ------------------------------------


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        ({"status": "failure", "data": {}}, "status"),
        ({"status": "success"}, "no 'data'"),
        ({"status": "success", "data": {"oc": {}}}, "last_price"),
        ({"status": "success", "data": {"last_price": 1.0, "oc": {}}}, "empty 'oc'"),
    ],
)
def test_malformed_chain_refuses(payload: dict[str, Any], match: str) -> None:
    with pytest.raises(DataError, match=match):
        normalize_chain(payload, underlying="NIFTY", expiry=EXPIRY, ts_receive=TS)


# --- candles --------------------------------------------------------------


def test_candles_are_ist_and_open_stamped() -> None:
    """FINDINGS.md F-087: epoch seconds, stamped at bar OPEN."""
    bars = normalize_candles(
        json.loads((FIXTURES / "intraday_index_5m.json").read_text()), interval_seconds=300
    )
    assert len(bars) == 110
    first = bars[0]
    assert first.ts_open.tzinfo is IST
    assert first.ts_open.strftime("%Y-%m-%d %H:%M") == "2026-08-26 09:15"
    assert (first.ts_close - first.ts_open).total_seconds() == 300
    assert first.open == 24341.95 and first.close == 24318.3


def test_option_candles_parse() -> None:
    """FINDINGS.md F-086: closes a manual section 31 'NOT verified' item."""
    bars = normalize_candles(
        json.loads((FIXTURES / "intraday_option_5m.json").read_text()), interval_seconds=300
    )
    assert len(bars) == 112
    assert all(b.volume is not None for b in bars)


def test_ragged_candle_arrays_refuse_rather_than_truncate() -> None:
    """zip() would silently drop bars off the end -- the [:-0] bug's cousin."""
    payload = {
        "open": [1.0, 2.0],
        "high": [1.0, 2.0],
        "low": [1.0, 2.0],
        "close": [1.0, 2.0],
        "volume": [1, 2],
        "timestamp": [1787715900.0],
    }
    with pytest.raises(DataError, match="unequal lengths"):
        normalize_candles(payload, interval_seconds=300)


def test_missing_candle_arrays_refuse() -> None:
    with pytest.raises(DataError, match="missing arrays"):
        normalize_candles({"open": [1.0]}, interval_seconds=300)


# --- expiries -------------------------------------------------------------


def test_expiries_parse_and_sort() -> None:
    expiries = normalize_expiries(json.loads((FIXTURES / "expirylist.json").read_text()))
    assert expiries[0] == date(2026, 9, 1)
    assert list(expiries) == sorted(expiries)
    assert len(expiries) == 18


def test_empty_expiry_list_refuses() -> None:
    with pytest.raises(DataError, match="expiry list"):
        normalize_expiries({"data": []})
