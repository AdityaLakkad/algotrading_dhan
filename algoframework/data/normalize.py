"""Broker payload -> canonical contracts.

PLAN.md Phase 1 task 4. **Every mapping here was read off a real payload**
pulled mid-session on 2026-08-27, not off documentation
(WORKFLOW.md section 1). The fixtures are in `tests/fixtures/dhan/` and every
mapping has a test against them.

The two decisions in this module that matter:

**Zero is not always absence, and absence is never zero.** Dhan writes "did not
trade" as ``0``. For a *price* that is unambiguous -- no option trades at zero
-- so ``last_price: 0`` becomes ``None``. For *open interest* it is not:
``oi: 0`` is a real, meaningful reading, and the strategy spec has
named guards that depend on distinguishing a zero base from a thin one. So OI
and volume keep their zeros. Getting this backwards in either direction
fabricates a number (see docs/FINDINGS.md F-085).

**Broker greeks never touch a quote.** They are returned in a parallel mapping
so they are structurally incapable of reaching a strategy
(GUARDRAILS.md section 2 rule 11).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from algoframework.core.clock import IST
from algoframework.core.contracts import BrokerGreeks, Candle, OptionQuote
from algoframework.core.errors import DataError

# ---------------------------------------------------------------------------
# Field mapping -- POST /v2/optionchain, verified 2026-08-27
#
# canonical name          <- Dhan key
# ---------------------------------------------------------------------------
CHAIN_FIELD_MAP: Mapping[str, str] = {
    "ltp": "last_price",
    "prev_close": "previous_close_price",
    "bid": "top_bid_price",
    "ask": "top_ask_price",
    "bid_qty": "top_bid_quantity",
    "ask_qty": "top_ask_quantity",
    "oi": "oi",
    "oi_prev": "previous_oi",
    "volume": "volume",
    "iv_broker": "implied_volatility",
    "security_id": "security_id",
}

#: Fields where Dhan's ``0`` means "no such thing", so it must become None.
#: Prices only. A price of zero is not a price.
_ZERO_MEANS_ABSENT: frozenset[str] = frozenset(
    {"last_price", "previous_close_price", "top_bid_price", "top_ask_price", "implied_volatility"}
)

#: Fields where ``0`` is a real reading and must be preserved. the strategy spec
#: section 3.2's OI guards explicitly branch on a zero base, so coercing these
#: to None would silently disable them.
_ZERO_IS_REAL: frozenset[str] = frozenset({"oi", "previous_oi", "volume"})


def _absent_if_zero(value: Any, *, key: str) -> Any:
    """Map Dhan's ``0``-for-absent to ``None``, for price-like fields only."""
    if value is None:
        return None
    if key in _ZERO_MEANS_ABSENT and value == 0:
        return None
    return value


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    return float(value)


def _as_int(value: Any) -> int | None:
    if value is None:
        return None
    return int(value)


@dataclass(frozen=True, slots=True)
class NormalizedChain:
    """A parsed option chain.

    ``greeks`` is keyed identically to ``quotes`` but kept separate on purpose
    -- see the module docstring.
    """

    spot: float
    quotes: Mapping[tuple[float, str], OptionQuote]
    greeks: Mapping[tuple[float, str], BrokerGreeks]
    ts_receive: datetime

    def __len__(self) -> int:
        return len(self.quotes)


def normalize_chain(
    payload: Mapping[str, Any],
    *,
    underlying: str,
    expiry: date,
    ts_receive: datetime,
) -> NormalizedChain:
    """``POST /v2/optionchain`` response -> canonical quotes.

    Raises rather than returning an empty chain on a malformed payload: an
    empty chain and a broken parse look identical downstream, and one of them
    is a DQ FATAL while the other is a bug.
    """
    if payload.get("status") not in (None, "success"):
        raise DataError(
            f"option chain response status={payload.get('status')!r}", reason="chain_status"
        )

    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise DataError("option chain payload has no 'data' object", reason="chain_malformed")

    spot = data.get("last_price")
    if spot is None:
        raise DataError("option chain payload has no underlying last_price", reason="chain_no_spot")

    oc = data.get("oc")
    if not isinstance(oc, Mapping) or not oc:
        raise DataError("option chain payload has an empty 'oc'", reason="chain_empty")

    quotes: dict[tuple[float, str], OptionQuote] = {}
    greeks: dict[tuple[float, str], BrokerGreeks] = {}

    for strike_key, node in oc.items():
        try:
            strike = float(strike_key)
        except (TypeError, ValueError) as exc:
            raise DataError(
                f"unparseable strike key {strike_key!r}", reason="chain_bad_strike"
            ) from exc
        if not isinstance(node, Mapping):
            continue

        for dhan_side, option_type in (("ce", "CE"), ("pe", "PE")):
            leg = node.get(dhan_side)
            if not isinstance(leg, Mapping) or not leg:
                # A side genuinely absent from the payload. Not an error --
                # the DQ gate decides whether a missing ATM leg is fatal.
                continue

            raw = {
                canonical: _absent_if_zero(leg.get(dhan_key), key=dhan_key)
                for canonical, dhan_key in CHAIN_FIELD_MAP.items()
            }

            ltp = _as_float(raw["ltp"])
            if ltp is None:
                # An untraded strike. 252 of 462 legs in a live payload
                # (FINDINGS.md F-085). Carrying it as a quote with ltp=0 is
                # what produces a fabricated -100% ltp_change_pct.
                continue

            security_id = raw["security_id"]
            key = (strike, option_type)
            quotes[key] = OptionQuote(
                # int in the chain, str in the scrip master (F-088). Coerced
                # here so every join uses one type.
                security_id="" if security_id is None else str(security_id),
                underlying=underlying,
                strike=strike,
                option_type=option_type,  # type: ignore[arg-type]
                expiry=expiry,
                ltp=ltp,
                prev_close=_as_float(raw["prev_close"]),
                bid=_as_float(raw["bid"]),
                ask=_as_float(raw["ask"]),
                bid_qty=_as_int(raw["bid_qty"]),
                ask_qty=_as_int(raw["ask_qty"]),
                oi=_as_int(raw["oi"]),
                oi_prev=_as_int(raw["oi_prev"]),
                volume=_as_int(raw["volume"]),
                iv_broker=_as_float(raw["iv_broker"]),
                # The chain has no exchange timestamp at all. F-084.
                ts_exchange=None,
                ts_receive=ts_receive,
            )

            g = leg.get("greeks")
            greeks[key] = (
                BrokerGreeks(
                    delta=_as_float(g.get("delta")),
                    gamma=_as_float(g.get("gamma")),
                    theta=_as_float(g.get("theta")),
                    vega=_as_float(g.get("vega")),
                )
                if isinstance(g, Mapping)
                else BrokerGreeks(None, None, None, None)
            )

    if not quotes:
        raise DataError("option chain contained no tradeable legs", reason="chain_no_legs")

    return NormalizedChain(spot=float(spot), quotes=quotes, greeks=greeks, ts_receive=ts_receive)


# ---------------------------------------------------------------------------
# Charts -- POST /v2/charts/intraday, verified 2026-08-27
# ---------------------------------------------------------------------------

_CANDLE_ARRAYS = ("open", "high", "low", "close", "volume", "timestamp")


def normalize_candles(payload: Mapping[str, Any], *, interval_seconds: int) -> tuple[Candle, ...]:
    """Columnar OHLCV arrays -> closed ``Candle`` objects.

    The payload is **columnar** -- six parallel arrays, not row objects -- and
    ``timestamp`` is a genuine Unix epoch stamped at the bar's **OPEN**
    (FINDINGS.md F-087). ``interval_seconds`` is what turns an open stamp into a
    close stamp; it is required rather than inferred, because inferring it from
    the first gap breaks across the overnight boundary.

    Array lengths are checked as equal before zipping. ``zip`` truncates to the
    shortest silently, which would drop bars off the end of the series without
    any error -- the same class of bug as the historical ``[:-0]`` slice.
    """
    missing = [k for k in _CANDLE_ARRAYS if k not in payload]
    if missing:
        raise DataError(f"candle payload missing arrays: {missing}", reason="candles_malformed")

    columns = {k: list(payload[k]) for k in _CANDLE_ARRAYS}
    lengths = {k: len(v) for k, v in columns.items()}
    if len(set(lengths.values())) != 1:
        raise DataError(f"candle arrays have unequal lengths: {lengths}", reason="candles_ragged")

    out: list[Candle] = []
    for i in range(next(iter(lengths.values()))):
        ts_open = datetime.fromtimestamp(float(columns["timestamp"][i]), tz=IST)
        volume = columns["volume"][i]
        out.append(
            Candle(
                ts_open=ts_open,
                ts_close=ts_open.fromtimestamp(ts_open.timestamp() + interval_seconds, tz=IST),
                open=float(columns["open"][i]),
                high=float(columns["high"][i]),
                low=float(columns["low"][i]),
                close=float(columns["close"][i]),
                volume=None if volume is None else int(volume),
            )
        )
    return tuple(out)


def normalize_expiries(payload: Mapping[str, Any]) -> tuple[date, ...]:
    """``POST /v2/optionchain/expirylist`` -> sorted dates."""
    data = payload.get("data")
    if not isinstance(data, list) or not data:
        raise DataError("expiry list payload has no 'data' array", reason="expirylist_empty")
    return tuple(sorted(date.fromisoformat(str(d)) for d in data))
