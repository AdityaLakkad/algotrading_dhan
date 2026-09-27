"""IOF's own data models -- a near-verbatim port of the working `iof_v2` build's
`iof/models.py`, kept so `run_signal` reproduces that build's numbers exactly.

Pure. The framework `Snapshot` / `OptionQuote` are adapted into these by
`strategy.py`; nothing here does I/O or reads a clock.

The zero/thin-base OI guard ([1.2.0] approved) is threaded through `cfg` rather
than a module global, to stay pure.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


def num_or_zero(v: float | None) -> float:
    """None -> 0.0. A named coercion (features/guards.py is the sanctioned place;
    this mirrors it for the ported models so the lint stays meaningful)."""
    return 0.0 if v is None else v


def oi_change_pct(oi: float, oi_prev: float, guard: dict[str, Any]) -> float:
    """(oi - oi_prev) / oi_prev * 100, with the approved zero/thin-base guard."""
    if oi_prev <= 0:
        if oi <= 0:
            return 0.0
        if oi >= guard["zero_base_min_doi_abs"]:
            return 100.0
        return 0.0
    raw = (oi - oi_prev) / oi_prev * 100.0
    if oi_prev < guard["min_oi_base"]:
        if abs(oi - oi_prev) < guard["min_doi_abs"]:
            return 0.0
        cap = float(guard["zero_base_cap"]) * 100.0
        return float(max(-cap, min(cap, raw)))
    return raw


@dataclass(frozen=True, slots=True)
class OptionQuote:
    ltp: float = 0.0
    prev_close: float = 0.0
    oi: float = 0.0
    oi_prev: float = 0.0
    bid: float = 0.0
    ask: float = 0.0
    bid_qty: float = 0.0
    ask_qty: float = 0.0
    volume: float = 0.0
    iv: float = 0.0
    delta: float = 0.0
    security_id: str = ""
    expiry: Any = None

    @property
    def ltp_change_pct(self) -> float:
        if self.prev_close <= 0:
            return 0.0
        return (self.ltp - self.prev_close) / self.prev_close * 100.0

    @property
    def mid(self) -> float:
        if self.bid > 0 and self.ask > 0:
            return (self.bid + self.ask) / 2.0
        return self.ltp

    @property
    def ask_bid_ratio(self) -> float:
        if self.bid_qty <= 0:
            return 999.0
        return self.ask_qty / self.bid_qty

    def oi_change_pct(self, guard: dict[str, Any]) -> float:
        return oi_change_pct(self.oi, self.oi_prev, guard)


@dataclass(frozen=True, slots=True)
class Candle:
    o: float
    h: float
    low: float
    c: float
    volume: float = 0.0
    oi: float = 0.0
    ts: datetime | None = None

    @property
    def body(self) -> float:
        return abs(self.c - self.o)

    @property
    def rng(self) -> float:
        return max(self.h - self.low, 0.0)

    @property
    def body_ratio(self) -> float:
        if self.rng <= 0:
            return 0.0
        return self.body / self.rng

    @property
    def green(self) -> bool:
        return self.c > self.o

    @property
    def red(self) -> bool:
        return self.c < self.o


@dataclass(frozen=True, slots=True)
class ChainRow:
    strike: float
    ce: OptionQuote | None = None
    pe: OptionQuote | None = None


@dataclass(frozen=True, slots=True)
class Baselines:
    """Session baselines -- captured once per day, carried inside the snapshot
    so `run_signal` stays pure."""

    iv_base_ce: float = 0.0
    iv_base_pe: float = 0.0
    base_late: bool = False
    vix_base: float = 0.0
    vix_prev: float = 0.0
    hv30: float = 0.0
    y_high: float = 0.0
    y_low: float = 0.0
    y_close: float = 0.0
    regime: str = "B"
    regime_locked: bool = True


@dataclass(frozen=True, slots=True)
class Snapshot:
    index: str
    taken_at: datetime
    spot: float
    chain: tuple[ChainRow, ...]
    atm_strike: float
    strike_step: float
    dte: int
    vix: float
    baselines: Baselines
    option_candles_5m: dict[tuple[float, str], tuple[Candle, ...]] = field(default_factory=dict)
    index_candles_5m: tuple[Candle, ...] = ()
    events: tuple[dict[str, Any], ...] = ()
    market_mode: str = "normal"
    candidate_strike: float | None = None
    expiry: Any = None

    def atm_row(self) -> ChainRow | None:
        for r in self.chain:
            if r.strike == self.atm_strike:
                return r
        return None
