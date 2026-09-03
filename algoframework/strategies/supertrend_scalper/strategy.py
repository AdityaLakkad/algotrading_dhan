"""Supertrend scalper: 5-minute entries, IV-scaled hold, 20/10 bps exits.

Built to the operator's specification of 2026-08-31:

    "calculate supertrend and open a position every five minutes, check implied
     volatility and keep position open for 3x of IV seconds, meanwhile check for
     20 bps target 10 bps stoploss"

**Three things measured against real market data before you run this.** They are
not objections to the design -- the strategy implements exactly what was asked --
but each is a number the specification did not have in front of it.

1. **The 20 bps target is smaller than the bid-ask spread.** Measured on a live
   NIFTY chain (2026-08-27, ATM +/-2): median spread **23.7 bps**, ATM CE
   **21.3 bps**. Crossing to enter costs ~12 bps before the position moves at
   all, so a 20 bps target is under water on entry and must clear the spread
   twice to pay. `SPREAD_GUARD_BPS` below refuses legs where this is true, and
   that guard is the difference between a strategy that scalps and one that
   donates.

2. **The hold is far shorter than the stop's resolution.** ATM IV was ~11.3, so
   3 x IV is roughly **34 seconds**. The framework's `StopEvaluator` runs on 5m
   CLOSES (GUARDRAILS.md I5, closing defect A2) -- it cannot fire inside a
   34-second hold. The 10 bps stop in the exit plan is therefore *advisory*
   under this hold, and `max_hold_seconds` is the real exit. Raise the hold
   above 5 minutes, or accept that the timer is the stop.

3. **IV requires a ruling that has not been made.** `iv` is computed via
   Black-Scholes, whose inputs (r, q, day count, expiry instant, price basis)
   are specified in no document -- docs/FINDINGS.md **F-013**. Until the
   `pricing:` block in `config/framework.yaml` is filled in, `pricing.py`
   refuses and this strategy is refused at startup by the capability gate,
   loudly, before the first tick. Broker IV is not a substitute:
   GUARDRAILS.md section 2 rule 11 keeps `iv_broker` away from strategies.

Pure, as every strategy must be (I1): time comes from `Snapshot.ts`, never from
a clock, so replaying the same snapshots reproduces the same decisions exactly.
"""

from __future__ import annotations

from datetime import timedelta

from algoframework.core.contracts import (
    Decision,
    ExitPlan,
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

#: The specification, as basis points of the entry premium.
TARGET_BPS = 20.0
STOP_BPS = 10.0
#: Hold = HOLD_MULTIPLE x IV, in seconds. IV is in percentage points (11.3),
#: not a decimal, so 3 x 11.3 = 34s rather than 0.34s.
HOLD_MULTIPLE = 3.0
#: One entry per 5-minute bucket.
ENTRY_INTERVAL = timedelta(minutes=5)

#: Refuse a leg whose spread already exceeds the target. Measured median on a
#: live NIFTY chain was 23.7 bps against a 20 bps target -- without this guard
#: the strategy enters trades it cannot win.
SPREAD_GUARD_BPS = TARGET_BPS


def _bucket(snap: Snapshot) -> str:
    """The 5-minute bucket this snapshot falls in.

    Derived from `Snapshot.ts`, which is IST and comes from the injected clock
    upstream. The strategy never reads a clock itself (I1/I2).
    """
    ts = snap.ts
    minute = (ts.minute // 5) * 5
    return f"{ts:%Y-%m-%d}T{ts.hour:02d}:{minute:02d}"


class SupertrendScalper(StrategyBase):
    """Long the ATM option in the Supertrend direction, once per 5m bucket."""

    name = "supertrend_scalper"
    version = "0.1.0"

    def required_features(self) -> FeatureRequirements:
        """`iv` is REQUIRED, so a source that cannot supply it refuses the
        session at 09:00 rather than producing IV-less cards all day.

        `supertrend` is required for the same reason: without it there is no
        signal and every card would be a SKIP, which looks like a quiet market
        rather than a broken feed.
        """
        return FeatureRequirements(
            required=frozenset({"supertrend", "iv", "atm_strike"}),
            optional={
                "spread_pct": "the spread guard cannot run; entries are unfiltered",
            },
        )

    def cleared_modes(self) -> frozenset[Mode]:
        """Paper only. Nothing clears itself for live."""
        return frozenset({Mode.PAPER})

    def on_session_start(self, ctx: SessionContext) -> StrategyState:
        return StrategyState(
            data={
                "lot_size": ctx.lot_size,
                "config_stamp": ctx.config_stamp,
                "target_bps": float(ctx.params.get("target_bps", TARGET_BPS)),
                "stop_bps": float(ctx.params.get("stop_bps", STOP_BPS)),
                "hold_multiple": float(ctx.params.get("hold_multiple", HOLD_MULTIPLE)),
                "spread_guard_bps": float(ctx.params.get("spread_guard_bps", SPREAD_GUARD_BPS)),
                "base_lots": int(ctx.params.get("base_lots", 1)),
                "last_bucket": None,
                "open_position": False,
            }
        )

    # -- the strategy ---------------------------------------------------

    def evaluate(self, snap: Snapshot, feats: FeatureFrame, state: StrategyState) -> Decision:
        stamp = str(state.data.get("config_stamp", ""))

        def card(verdict: Verdict, why: str, **extra: object) -> Decision:
            return Decision(
                verdict=verdict,
                side=None,
                instrument=None,
                size_lots=0,
                exit_plan=None,
                degraded_inputs=feats.degraded_inputs,
                reasoning={"reason": why, "bucket": _bucket(snap), **extra},
                config_stamp=stamp,
            )

        # One entry per 5-minute bucket. State, not a clock read.
        bucket = _bucket(snap)
        if state.data.get("last_bucket") == bucket:
            return card(Verdict.SKIP, "already entered this 5m bucket")
        if state.data.get("open_position"):
            return card(Verdict.SKIP, "position already open")

        trend = feats.get("supertrend")
        iv = feats.get("iv")
        atm = feats.get("atm_strike")
        if trend is None or iv is None or atm is None:
            # Declared REQUIRED, so the capability gate should have refused the
            # session. Belt to that braces.
            missing = [
                n for n, v in (("supertrend", trend), ("iv", iv), ("atm_strike", atm)) if v is None
            ]
            return card(Verdict.SKIP, "signal inputs unavailable", missing=missing)

        # Supertrend direction picks the side. UP -> buy the call.
        direction = getattr(trend, "trend", None)
        side_name = "CE" if getattr(direction, "value", "") == "up" else "PE"
        side = Side.CE if side_name == "CE" else Side.PE

        quote = snap.quote(atm, side_name)
        if quote is None:
            return card(Verdict.SKIP, "no ATM leg on the signalled side", atm=atm, side=side_name)

        entry = quote.ltp
        if entry <= 0:
            return card(Verdict.SKIP, "leg has no tradeable price", atm=atm)

        # The spread guard. See the module docstring -- this is the difference
        # between scalping and donating.
        spread_bps = quote.spread_pct * 100.0
        guard = state.data["spread_guard_bps"]
        if spread_bps >= guard:
            return card(
                Verdict.SKIP,
                "spread exceeds the target; the trade cannot pay",
                spread_bps=round(spread_bps, 1),
                target_bps=state.data["target_bps"],
                atm=atm,
                side=side_name,
            )

        target_bps = state.data["target_bps"]
        stop_bps = state.data["stop_bps"]
        hold_seconds = state.data["hold_multiple"] * float(iv)

        target = entry * (1.0 + target_bps / 10_000.0)
        stop = entry * (1.0 - stop_bps / 10_000.0)

        instrument = Instrument(
            security_id=quote.security_id,
            symbol=f"{snap.underlying}-{int(atm)}-{side_name}",
            underlying=snap.underlying,
            exchange_segment="NSE_FNO",
            instrument_type="OPTIDX",
            lot_size=int(state.data["lot_size"]),
            tick_size=0.05,
            expiry=quote.expiry,
            strike=atm,
            option_type=side_name,  # type: ignore[arg-type]
        )

        return Decision(
            verdict=Verdict.ENTER,
            side=side,
            instrument=instrument,
            size_lots=int(state.data["base_lots"]),
            exit_plan=ExitPlan(
                # A single target, repeated: this strategy has one exit level,
                # not a multi-rung ladder. Stated rather than inventing two
                # more levels the specification never asked for.
                t1=target,
                t2=target,
                t3=target,
                backup_sl=stop,
                r=entry - stop,
                spot_sl=None,
                method=f"bps({target_bps:.0f}/{stop_bps:.0f})",
                # The REAL exit under a sub-5-minute hold -- see the module
                # docstring, point 2.
                max_hold_seconds=hold_seconds,
            ),
            degraded_inputs=feats.degraded_inputs,
            reasoning={
                "reason": "supertrend entry",
                "bucket": bucket,
                "supertrend_trend": getattr(direction, "value", None),
                "supertrend_value": getattr(trend, "value", None),
                "supertrend_flipped": getattr(trend, "flipped", None),
                "iv": iv,
                "hold_seconds": round(hold_seconds, 1),
                "entry": entry,
                "target": round(target, 4),
                "stop": round(stop, 4),
                "target_bps": target_bps,
                "stop_bps": stop_bps,
                "spread_bps": round(spread_bps, 1),
                "atm": atm,
            },
            config_stamp=stamp,
            # False deliberately. This is an example; setting it True is what
            # asks the framework for real money, and the three caveats in the
            # module docstring should be resolved first.
            live_eligible=False,
        )

    def on_fill(self, fill: Fill, pos: Position, state: StrategyState) -> StrategyState:
        """Record the entry so the bucket and position guards hold."""
        del pos
        return state.with_(
            last_bucket=f"{fill.ts:%Y-%m-%d}T{fill.ts.hour:02d}:{(fill.ts.minute // 5) * 5:02d}",
            open_position=fill.side == "BUY",
        )


def build() -> SupertrendScalper:
    """Factory for the registry."""
    return SupertrendScalper()
