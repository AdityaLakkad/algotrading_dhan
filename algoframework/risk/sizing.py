"""Position sizing. Lots, size factor, and the per-trade cap.

The framework supplies the MECHANISM; the strategy and config supply the
numbers. A strategy's specific rules -- base lots, a DTE-0 reduction, a per-trade cap's
behaviour when it binds (docs/FINDINGS.md F-051) -- are strategy parameters and
are deliberately not hardcoded here.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from algoframework.core.errors import DataError
from algoframework.risk.capital import ResolvedRisk


@dataclass(frozen=True, slots=True)
class SizingResult:
    lots: int
    qty: int
    worst_case_loss: float
    capped_by: str = ""

    @property
    def is_tradeable(self) -> bool:
        return self.lots > 0


def size(
    *,
    requested_lots: int,
    lot_size: int,
    entry_price: float,
    stop_price: float,
    risk: ResolvedRisk,
    size_factor: float = 1.0,
    live_max_lots: int | None = None,
) -> SizingResult:
    """Resolve a requested size against the per-trade cap and the streak brake.

    **Reduces, never increases.** A sizing function that could round up would
    turn a risk control into a risk amplifier.

    The per-trade cap REDUCES lots until the worst case fits. A strategy's manual may
    not say what happens when the cap binds (F-051); reducing is the only
    behaviour that is safe under every reading, and the `capped_by` field makes
    it visible on the card rather than silent.
    """
    if lot_size <= 0:
        raise DataError(f"lot_size must be positive, got {lot_size}", reason="sizing_lot_size")
    if entry_price <= 0:
        raise DataError(f"entry price must be positive, got {entry_price}", reason="sizing_entry")
    if stop_price >= entry_price:
        raise DataError(
            f"stop {stop_price} is not below entry {entry_price}; risk per unit would be "
            "zero or negative",
            reason="sizing_stop_above_entry",
        )

    capped_by = ""
    lots = max(0, requested_lots)

    # Streak brake. Floor, never round up.
    if size_factor != 1.0:
        reduced = math.floor(lots * size_factor)
        if reduced != lots:
            capped_by = "streak"
        lots = reduced

    ceiling = risk.max_lots if live_max_lots is None else min(risk.max_lots, live_max_lots)
    if lots > ceiling:
        lots, capped_by = ceiling, "lot_ceiling"

    risk_per_unit = entry_price - stop_price
    while lots > 0 and lots * lot_size * risk_per_unit > risk.per_trade_max_loss:
        lots -= 1
        capped_by = "per_trade_risk"

    return SizingResult(
        lots=lots,
        qty=lots * lot_size,
        worst_case_loss=lots * lot_size * risk_per_unit,
        capped_by=capped_by,
    )
