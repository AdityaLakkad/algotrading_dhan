"""The risk overlay. Locks, kill switch, streak, cooldown, halts.

GUARDRAILS.md **I7 — locks block ORDERS, never scanning.** Kill switch, soft
lock, hard flat, streak limits and cooldowns sit on the order path only.
Scanning, scoring, logging and card persistence continue under every lock
state, because "a locked session is still generating evidence. Losing that
evidence is losing the only thing that eventually answers whether the edge is
real."

This module is a pure decision function over explicit state. It has no side
effects, reads no clock of its own, and cannot place or block anything by
itself -- `OrderManager.place()` calls it, and that is the only path to the
wire (ARCHITECTURE.md section 8, closing defect **A5**).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from algoframework.risk.capital import ResolvedRisk

#: GUARDRAILS.md section 4: checked EVERY loop iteration, not once at startup.
KILL_FILE = Path("state/KILL")


@dataclass(frozen=True, slots=True)
class OverlayState:
    """Everything the overlay needs to decide. Supplied by the runtime.

    Explicit rather than read from the world so the decision is reproducible:
    the same state always yields the same verdict, which is what makes the
    lock behaviour testable without a clock or a filesystem.
    """

    day_pnl: float = 0.0
    consecutive_losses: int = 0
    open_lots: int = 0
    last_exit_at: datetime | None = None
    #: Soft lock is STICKY -- GUARDRAILS.md section 4: "no release on recovery".
    #: Once set it stays set for the session, even if P&L recovers.
    soft_locked: bool = False
    hard_flat: bool = False
    kill_file_present: bool = False
    slippage_bps: float = 0.0
    vix: float | None = None


@dataclass(frozen=True, slots=True)
class OverlayVerdict:
    """Whether an order may proceed, and why not."""

    allowed: bool
    reasons: tuple[str, ...] = ()
    #: Size multiplier applied before the order is built (streak brake).
    size_factor: float = 1.0
    #: Lock states that should be persisted back onto the session.
    becomes_soft_locked: bool = False
    becomes_hard_flat: bool = False

    def __bool__(self) -> bool:
        return self.allowed


#: GUARDRAILS.md section 4 / the strategy spec.
STREAK_HALVE_AT = 2
STREAK_FLAT_AT = 3
COOLDOWN = timedelta(minutes=15)
VIX_FREEZE_ADDS_ABOVE = 20.0


def evaluate(
    state: OverlayState,
    risk: ResolvedRisk,
    *,
    now: datetime,
    is_add: bool = False,
) -> OverlayVerdict:
    """Decide whether an order may be placed. Never touches scanning.

    Order of checks runs hardest-first, so the most serious reason is the one
    reported: kill file, hard flat, soft lock, then the graded controls.
    """
    reasons: list[str] = []
    becomes_soft = False
    becomes_hard = False

    # -- absolute stops -------------------------------------------------
    if state.kill_file_present:
        reasons.append(f"kill file present ({KILL_FILE})")

    if state.hard_flat or state.day_pnl <= -risk.hard_flat_loss:
        becomes_hard = state.day_pnl <= -risk.hard_flat_loss
        reasons.append(f"hard flat: day P&L {state.day_pnl:.0f} <= -{risk.hard_flat_loss:.0f}")

    if state.day_pnl >= risk.profit_circuit:
        reasons.append(f"profit circuit: day P&L {state.day_pnl:.0f} >= {risk.profit_circuit:.0f}")

    # Sticky: once locked, stays locked regardless of recovery.
    if state.soft_locked or state.day_pnl <= -risk.soft_lock_loss:
        becomes_soft = state.day_pnl <= -risk.soft_lock_loss
        reasons.append(
            f"soft lock (sticky): day P&L {state.day_pnl:.0f} <= -{risk.soft_lock_loss:.0f}"
        )

    if state.consecutive_losses >= STREAK_FLAT_AT:
        reasons.append(f"streak: {state.consecutive_losses} consecutive losses")

    if state.slippage_bps > risk.slippage_halt_bps:
        reasons.append(f"slippage {state.slippage_bps:.1f} bps > {risk.slippage_halt_bps:.1f} bps")

    if state.open_lots >= risk.max_lots:
        reasons.append(f"position cap: {state.open_lots} >= {risk.max_lots} lots")

    # -- cooldown, on new entries only ----------------------------------
    if not is_add and state.last_exit_at is not None:
        elapsed = now - state.last_exit_at
        if elapsed < COOLDOWN:
            remaining = COOLDOWN - elapsed
            reasons.append(f"cooldown: {remaining.total_seconds():.0f}s remaining")

    # -- adds are frozen in a VIX panic ---------------------------------
    if is_add and state.vix is not None and state.vix > VIX_FREEZE_ADDS_ABOVE:
        reasons.append(f"adds frozen: VIX {state.vix:.1f} > {VIX_FREEZE_ADDS_ABOVE}")

    # -- streak brake (a size cut, not a block) -------------------------
    size_factor = 0.5 if state.consecutive_losses >= STREAK_HALVE_AT else 1.0

    return OverlayVerdict(
        allowed=not reasons,
        reasons=tuple(reasons),
        size_factor=size_factor,
        becomes_soft_locked=becomes_soft,
        becomes_hard_flat=becomes_hard,
    )


def kill_file_present(path: Path = KILL_FILE) -> bool:
    """Checked every loop iteration. GUARDRAILS.md section 4."""
    return path.exists()
