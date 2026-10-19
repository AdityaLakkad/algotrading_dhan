"""Plain data carriers for the monitor.

Independent of `algoframework` by design: the monitor never imports the trading
framework, so a change or a crash in one cannot reach the other.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any


@dataclass(frozen=True, slots=True)
class Leg:
    """One option leg as scored. Missing broker values arrive here as 0.0 --
    exactly as the strategy sees them -- and `missing` records which ones were
    absent so the UI can say so instead of hiding it."""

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
    missing: tuple[str, ...] = ()

    @property
    def ltp_chg_pct(self) -> float:
        return 0.0 if self.prev_close <= 0 else (self.ltp - self.prev_close) / self.prev_close * 100.0

    @property
    def ask_bid_ratio(self) -> float:
        return 999.0 if self.bid_qty <= 0 else self.ask_qty / self.bid_qty


@dataclass(frozen=True, slots=True)
class Bar:
    """A 5-minute candle. `ts` is the bar's CLOSE time."""

    o: float
    h: float
    low: float
    c: float
    volume: float = 0.0
    ts: datetime | None = None

    @property
    def body(self) -> float:
        return abs(self.c - self.o)

    @property
    def rng(self) -> float:
        return max(self.h - self.low, 0.0)

    @property
    def body_ratio(self) -> float:
        return 0.0 if self.rng <= 0 else self.body / self.rng

    @property
    def green(self) -> bool:
        return self.c > self.o

    @property
    def red(self) -> bool:
        return self.c < self.o


@dataclass(frozen=True, slots=True)
class DayBaseline:
    """Frozen once per day at the first capture."""

    trade_date: date
    captured_at: datetime
    iv_base_ce: float | None
    iv_base_pe: float | None
    vix_base: float | None
    vix_prev: float | None
    hv30: float | None
    y_high: float | None
    y_low: float | None
    y_close: float | None
    regime: str | None
    base_late: bool

    def to_json(self) -> dict[str, Any]:
        return {
            "trade_date": self.trade_date.isoformat(),
            "captured_at": self.captured_at.isoformat(),
            "iv_base_ce": self.iv_base_ce,
            "iv_base_pe": self.iv_base_pe,
            "vix_base": self.vix_base,
            "vix_prev": self.vix_prev,
            "hv30": self.hv30,
            "y_high": self.y_high,
            "y_low": self.y_low,
            "y_close": self.y_close,
            "regime": self.regime,
            "base_late": self.base_late,
        }

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> DayBaseline:
        return cls(
            trade_date=date.fromisoformat(d["trade_date"]),
            captured_at=datetime.fromisoformat(d["captured_at"]),
            iv_base_ce=d.get("iv_base_ce"),
            iv_base_pe=d.get("iv_base_pe"),
            vix_base=d.get("vix_base"),
            vix_prev=d.get("vix_prev"),
            hv30=d.get("hv30"),
            y_high=d.get("y_high"),
            y_low=d.get("y_low"),
            y_close=d.get("y_close"),
            regime=d.get("regime"),
            base_late=bool(d.get("base_late", False)),
        )


@dataclass(frozen=True, slots=True)
class MarketView:
    """Everything one evaluation reads -- a frozen photo of the live store."""

    index: str
    now: datetime
    spot: float
    chain: dict[float, dict[str, Leg]]  # strike -> {"CE": Leg, "PE": Leg}
    atm: float
    step: float
    dte: int
    vix: float
    baseline: DayBaseline | None
    index_bars: tuple[Bar, ...] = ()
    leg_bars: dict[str, tuple[Bar, ...]] = field(default_factory=dict)  # "CE"/"PE" at ATM
    expiry: date | None = None
    events: tuple[dict[str, Any], ...] = ()
