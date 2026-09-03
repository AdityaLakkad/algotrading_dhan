"""A complete, runnable strategy in one file. Copy this to start a new one.

A deliberately minimal strategy. It exists to show the seam, and to prove the
framework runs a strategy it knows nothing about. Real strategies arrive as sibling directories
with the same shape.

What it does: buys the ATM call when the underlying is up on the day by more
than a configured threshold and the leg has a two-sided book. It is not a good
strategy and is not meant to be one -- it is the smallest thing that exercises
every part of the contract.

Everything a strategy may touch is imported at the top. If you find yourself
wanting something that is not importable here -- the clock, the broker, the
mode -- that is the design telling you no, and `tools/lint` will fail the
commit (GUARDRAILS.md I1).
"""

from __future__ import annotations

from algoframework.core.contracts import (
    Decision,
    FeatureRequirements,
    Fill,
    Instrument,
    Position,
    Side,
    Snapshot,
    Verdict,
)
from algoframework.core.modes import Mode
from algoframework.features.base import FeatureFrame
from algoframework.strategies.base import SessionContext, StrategyBase, StrategyState


class MomentumExample(StrategyBase):
    """Buy the ATM call on an up day with a quotable book."""

    name = "example_momentum"
    version = "0.1.0"

    def required_features(self) -> FeatureRequirements:
        """Declared up front, checked once at session start.

        `spot_move_pct` is REQUIRED: without it this strategy has no signal at
        all, so a source that cannot supply it must refuse the session rather
        than run a strategy that always skips. `atm_strike` is likewise load-
        bearing. `pcr` is optional -- it only sharpens sizing.
        """
        return FeatureRequirements(
            required=frozenset({"spot_move_pct", "atm_strike"}),
            optional={"pcr": "size stays at the base lot without a PCR read"},
        )

    def cleared_modes(self) -> frozenset[Mode]:
        """Paper only. Nothing clears itself for live."""
        return frozenset({Mode.PAPER})

    def on_session_start(self, ctx: SessionContext) -> StrategyState:
        return StrategyState(
            data={
                "lot_size": ctx.lot_size,
                "entry_threshold_pct": float(ctx.params.get("entry_threshold_pct", 0.30)),
                "max_spread_pct": float(ctx.params.get("max_spread_pct", 1.0)),
                "base_lots": int(ctx.params.get("base_lots", 1)),
                "traded_today": False,
            }
        )

    def evaluate(self, snap: Snapshot, feats: FeatureFrame, state: StrategyState) -> Decision:
        """Pure. Reads only its three arguments."""
        stamp = state.data.get("config_stamp", "")

        def card(verdict: Verdict, why: str, **extra: object) -> Decision:
            return Decision(
                verdict=verdict,
                side=None,
                instrument=None,
                size_lots=0,
                exit_plan=None,
                degraded_inputs=feats.degraded_inputs,
                reasoning={"reason": why, **extra},
                config_stamp=stamp,
            )

        # One position per day. State, not a clock read.
        if state.data.get("traded_today"):
            return card(Verdict.SKIP, "already traded today")

        move = feats.get("spot_move_pct")
        atm = feats.get("atm_strike")
        if move is None or atm is None:
            # Required features were declared, so this is belt-and-braces:
            # the capability gate should have refused the session already.
            return card(Verdict.SKIP, "signal inputs unavailable")

        threshold = state.data["entry_threshold_pct"]
        if move < threshold:
            return card(
                Verdict.SKIP, "move below threshold", spot_move_pct=move, threshold=threshold
            )

        quote = snap.quote(atm, "CE")
        if quote is None:
            return card(Verdict.SKIP, "no ATM call in the chain", atm=atm)

        # spread_pct returns the 999.0 sentinel on an invalid book, which fails
        # this comparison rather than passing quietly (ARCHITECTURE.md 3.1).
        if quote.spread_pct > state.data["max_spread_pct"]:
            return card(Verdict.SKIP, "spread too wide", spread_pct=quote.spread_pct, atm=atm)

        instrument = Instrument(
            security_id=quote.security_id,
            symbol=f"{snap.underlying}-{int(atm)}-CE",
            underlying=snap.underlying,
            exchange_segment="NSE_FNO",
            instrument_type="OPTIDX",
            lot_size=state.data["lot_size"],
            tick_size=0.05,
            expiry=quote.expiry,
            strike=atm,
            option_type="CE",
        )

        return Decision(
            verdict=Verdict.ENTER,
            side=Side.CE,
            instrument=instrument,
            size_lots=state.data["base_lots"],
            exit_plan=None,
            degraded_inputs=feats.degraded_inputs,
            reasoning={
                "reason": "up day with a quotable ATM call",
                "spot_move_pct": move,
                "threshold": threshold,
                "atm": atm,
                "spread_pct": quote.spread_pct,
                "pcr": feats.get("pcr"),
            },
            config_stamp=stamp,
            # False by default and left False: this strategy is an example.
            # Setting it True is what asks the framework for real money.
            live_eligible=False,
        )

    def on_fill(self, fill: Fill, pos: Position, state: StrategyState) -> StrategyState:
        """State changes only through the returned value."""
        del fill, pos
        return state.with_(traded_today=True)


def build() -> MomentumExample:
    """Factory for the registry. `REGISTRY.register("example_momentum", build)`."""
    return MomentumExample()
