"""Session capital, resolved once and stamped.

PLAN.md Phase 4: "Capital resolves **once at session start** and is stamped
into the session record." All risk constants are percentages of it, so that the
same configuration behaves proportionally at Rs 1L and at Rs 10L.

Capital is deliberately NOT in the config stamp (docs/FINDINGS.md F-061): it is
a column on `sessions`, not an input to the cohort hash. Were it hashed, every
top-up would start a new cohort and Gate-1's "50 closed trades on ONE stamp"
would be unreachable by construction.
"""

from __future__ import annotations

from dataclasses import dataclass

from algoframework.core.config import RiskConfig
from algoframework.core.errors import ConfigError


@dataclass(frozen=True, slots=True)
class ResolvedRisk:
    """Percentages turned into rupees, once, for this session."""

    session_capital: float
    per_trade_max_loss: float
    soft_lock_loss: float
    hard_flat_loss: float
    profit_circuit: float
    net_cost_floor_rupees: float
    slippage_halt_bps: float
    max_lots: int
    live_max_lots: int

    def describe(self) -> dict[str, float]:
        return {
            "session_capital": self.session_capital,
            "per_trade_max_loss": self.per_trade_max_loss,
            "soft_lock_loss": self.soft_lock_loss,
            "hard_flat_loss": self.hard_flat_loss,
            "profit_circuit": self.profit_circuit,
        }


def resolve(capital: float, config: RiskConfig) -> ResolvedRisk:
    """Turn percentages into rupees for a given session capital.

    Refuses non-positive capital rather than producing zero-rupee limits, which
    would read as "no risk allowed" or, worse, divide to nothing downstream.
    """
    if capital <= 0:
        raise ConfigError(
            f"session capital must be positive, got {capital}. Risk limits are "
            "percentages of it and would resolve to zero.",
            reason="capital_nonpositive",
        )

    return ResolvedRisk(
        session_capital=capital,
        per_trade_max_loss=capital * config.per_trade_pct / 100.0,
        soft_lock_loss=capital * config.soft_lock_pct / 100.0,
        hard_flat_loss=capital * config.hard_flat_pct / 100.0,
        profit_circuit=capital * config.profit_circuit_pct / 100.0,
        # PLAN.md Phase 4: "keep absolute -- it's a cost, not a risk".
        net_cost_floor_rupees=config.net_cost_floor_rupees,
        slippage_halt_bps=config.slippage_halt_bps,
        max_lots=config.max_lots,
        live_max_lots=config.live_max_lots,
    )
