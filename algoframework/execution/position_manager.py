"""Positions, reconstructed from fills. Never from a decision.

GUARDRAILS.md **I6 — position state comes from fills.** `Position` has no
public mutators and this is its only construction path. There is no code path
anywhere in the tree that sets quantity, average price or state from a signal
price, and a test asserts it.

Why it matters: a position built from what you *intended* diverges from the
broker the first time a fill is partial, rejected, or priced differently from
the quote. The divergence is silent and compounds. Broker truth is the only
truth.
"""

from __future__ import annotations

from algoframework.core.contracts import Fill, Position
from algoframework.core.errors import DataError


class PositionManager:
    """Builds and updates positions from `Fill` records only."""

    @staticmethod
    def from_fills(fills: tuple[Fill, ...]) -> Position | None:
        """Fold fills into a position. ``None`` when flat or when there are none.

        Average price is the weighted average of the OPENING side only. Booking
        out half a position does not change what the remaining half cost, so
        realised P&L is separated rather than blended into the average -- which
        is also what makes `ref_qty` meaningful for the trail.
        """
        if not fills:
            return None

        instrument = fills[0].instrument
        if any(f.instrument.security_id != instrument.security_id for f in fills):
            raise DataError(
                "cannot build one position from fills across instruments",
                reason="position_mixed_instruments",
            )

        ordered = sorted(fills, key=lambda f: f.ts)
        qty = 0
        cost = 0.0
        realized = 0.0
        ref_qty = 0

        for fill in ordered:
            signed = fill.qty if fill.side == "BUY" else -fill.qty

            if qty == 0 or (qty > 0) == (signed > 0):
                # Opening or adding: the fill joins the cost basis.
                cost += fill.qty * fill.price
                qty += signed
            else:
                # Reducing: realise against the running average, and only the
                # portion that actually closes.
                # Explicit branch, not `cost/abs(qty) if qty else 0.0`: qty is
                # non-zero on this path by construction (we are in the reducing
                # branch), so a zero here is a defect, not an absent value.
                if qty == 0:  # pragma: no cover - unreachable by construction
                    raise DataError("reducing a flat position", reason="position_reduce_when_flat")
                avg = cost / abs(qty)
                closing = min(abs(signed), abs(qty))
                direction = 1.0 if qty > 0 else -1.0
                realized += closing * (fill.price - avg) * direction
                cost -= closing * avg
                qty += signed
                if qty == 0:
                    cost = 0.0

            ref_qty = max(ref_qty, abs(qty))

        if qty == 0:
            return None

        return Position(
            instrument=instrument,
            qty=qty,
            avg_price=cost / abs(qty),
            # Largest size ever held. The strategy spec pins the trail's
            # rupee<->price conversion to this so BOOKING NEVER MOVES THE STOP.
            ref_qty=ref_qty,
            realized_pnl=realized,
            fills=tuple(ordered),
        )

    @staticmethod
    def unrealized(position: Position, mark: float) -> float:
        """Mark-to-market on the open quantity. Requires a real mark."""
        if mark <= 0:
            raise DataError(
                f"non-positive mark for {position.instrument.security_id}: {mark}",
                reason="position_bad_mark",
            )
        return (mark - position.avg_price) * position.qty

    @staticmethod
    def rupee_pnl(position: Position, mark: float) -> float:
        """Realised plus unrealised, in rupees."""
        return position.realized_pnl + PositionManager.unrealized(position, mark)
