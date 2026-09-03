"""SMA crossover: a 14-second mean of spot against a 20-second mean.

Built to the operator's request of 2026-09-03:

    "run a simple moving average on 14 second average and 20 second average,
     strictly paper trading, and test if everything works in the paper trading
     framework."

**What it does.** On the snapshot where the fast (14s) mean of the underlying
crosses *above* the slow (20s) mean -- a golden cross -- it buys the ATM call.
On a death cross it buys the ATM put. Every other snapshot is a SKIP, logged in
full. One entry per 5-minute bucket; an open position blocks a new one.

**Three things measured against the real framework before you run this.** None
is an objection to the design -- it does exactly what was asked -- but each is a
number or a limit the request did not have in front of it.

1. **"14 seconds" is a wall-clock window, and the REST paper path samples the
   spot about once every 3 seconds** (the Dhan chain throttle, F-089). So the
   14s mean is the average of ~4-5 readings and the 20s mean ~6-7. The averages
   are honest trailing means over the requested windows; they are just thin.
   The windows are parameters -- widen them, or move to the WS feed, for a
   denser series. Until a window is *covered*, `sma_fast` / `sma_slow` are
   reported unavailable and NAMED, never a half-warmed number (GUARDRAILS.md I4).

2. **The crossover is edge-triggered by the feature layer, not by strategy
   state.** `features/rolling.py` remembers whether fast was above slow on the
   previous snapshot and only emits `sma_signal == "golden_cross"` on the
   snapshot the relationship flips. So a persistent signal does not re-fire even
   between fills. The per-bucket / open-position guards below are a second line
   of defence: `Session` now threads fills into `on_fill` (docs/FINDINGS.md
   F-104, resolved 2026-09-03), so they are live in `run_paper` too.

3. **A sub-5-minute edge cannot be stopped out on price.** The framework's
   `StopEvaluator` runs on 5m CLOSES (GUARDRAILS.md I5, defect A2). The
   `backup_sl` in the exit plan is therefore advisory under a short hold;
   `max_hold_seconds` is the real exit. The spread guard refuses any leg whose
   quoted spread already exceeds the target, so the strategy does not enter
   trades it cannot win (measured median NIFTY ATM +/-2 spread: 23.7 bps).

Pure, as every strategy must be (I1): time comes from `Snapshot.ts`, the
averages arrive on the `FeatureFrame`, and replaying the same snapshots and the
same frames reproduces the same decisions exactly.
"""

from __future__ import annotations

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

#: Window lengths, in seconds. The request's numbers.
FAST_SECONDS = 14.0
SLOW_SECONDS = 20.0
#: Exit levels, in basis points of the entry premium.
TARGET_BPS = 40.0
STOP_BPS = 20.0
#: Time-boxed exit. The edge is a short-horizon crossover, not a level.
MAX_HOLD_SECONDS = 300.0
#: Minimum |fast - slow| gap, in bps, for a crossover to count. 0.0 == a pure
#: crossover, exactly as asked; a deliberate chosen value, not an absent one.
NOISE_BAND_BPS = 0.0


def _bucket(snap: Snapshot) -> str:
    """The 5-minute bucket this snapshot falls in, from `Snapshot.ts` alone."""
    ts = snap.ts
    return f"{ts:%Y-%m-%d}T{ts.hour:02d}:{(ts.minute // 5) * 5:02d}"


class SmaCrossover(StrategyBase):
    """Buy the ATM option on a 14s/20s spot-mean crossover. Paper only."""

    name = "sma_crossover"
    version = "0.1.0"

    def required_features(self) -> FeatureRequirements:
        """`sma_fast`, `sma_slow` and `sma_signal` are REQUIRED: without them
        there is no signal at all, and a source that cannot supply `spot` must
        refuse the session at 09:00 rather than SKIP all day.
        """
        return FeatureRequirements(
            required=frozenset({"sma_fast", "sma_slow", "sma_signal", "atm_strike"}),
            optional={},
        )

    def cleared_modes(self) -> frozenset[Mode]:
        """Paper only, and structurally so -- nothing clears itself for live."""
        return frozenset({Mode.PAPER})

    def on_session_start(self, ctx: SessionContext) -> StrategyState:
        target_bps = float(ctx.params.get("target_bps", TARGET_BPS))
        return StrategyState(
            data={
                "lot_size": ctx.lot_size,
                "config_stamp": ctx.config_stamp,
                "fast_seconds": float(ctx.params.get("sma_fast_seconds", FAST_SECONDS)),
                "slow_seconds": float(ctx.params.get("sma_slow_seconds", SLOW_SECONDS)),
                "target_bps": target_bps,
                "stop_bps": float(ctx.params.get("stop_bps", STOP_BPS)),
                "spread_guard_bps": float(ctx.params.get("spread_guard_bps", target_bps)),
                # A crossover with |fast - slow| below this is treated as noise,
                # not signal. Default 0.0 -> a pure crossover, exactly as asked.
                # On a flat afternoon the two means agree to float precision and
                # jitter flips the sign; raise this to require a real gap.
                "min_gap_bps": float(ctx.params.get("min_gap_bps", NOISE_BAND_BPS)),
                "max_hold_seconds": float(ctx.params.get("max_hold_seconds", MAX_HOLD_SECONDS)),
                "base_lots": int(ctx.params.get("base_lots", 1)),
                # Off by default. Setting it is what lets an ENTER card become a
                # (paper) order; "strictly paper" is still guaranteed by
                # cleared_modes, the PaperBroker and the disarmed OrderManager.
                "paper_execute": bool(ctx.params.get("paper_execute", False)),
                "last_bucket": None,
                "open_position": False,
            }
        )

    def evaluate(self, snap: Snapshot, feats: FeatureFrame, state: StrategyState) -> Decision:
        stamp = str(state.data.get("config_stamp", ""))
        bucket = _bucket(snap)

        def card(verdict: Verdict, why: str, **extra: object) -> Decision:
            return Decision(
                verdict=verdict,
                side=None,
                instrument=None,
                size_lots=0,
                exit_plan=None,
                degraded_inputs=feats.degraded_inputs,
                reasoning={"reason": why, "bucket": bucket, **extra},
                config_stamp=stamp,
            )

        if state.data.get("last_bucket") == bucket:
            return card(Verdict.SKIP, "already entered this 5m bucket")
        if state.data.get("open_position"):
            return card(Verdict.SKIP, "position already open")

        fast = feats.get("sma_fast")
        slow = feats.get("sma_slow")
        signal = feats.get("sma_signal")
        atm = feats.get("atm_strike")
        if fast is None or slow is None or signal is None or atm is None:
            missing = [
                n
                for n, v in (
                    ("sma_fast", fast),
                    ("sma_slow", slow),
                    ("sma_signal", signal),
                    ("atm_strike", atm),
                )
                if v is None
            ]
            return card(
                Verdict.SKIP, "signal inputs unavailable (windows warming)", missing=missing
            )

        gap_bps = (fast - slow) / slow * 10_000.0
        if signal not in ("golden_cross", "death_cross"):
            return card(
                Verdict.SKIP,
                "no crossover on this snapshot",
                sma_signal=signal,
                sma_fast=fast,
                sma_slow=slow,
                gap_bps=round(gap_bps, 2),
            )

        min_gap = state.data["min_gap_bps"]
        if abs(gap_bps) < min_gap:
            return card(
                Verdict.SKIP,
                "crossover within the noise band",
                sma_signal=signal,
                gap_bps=round(gap_bps, 4),
                min_gap_bps=min_gap,
            )

        side_name = "CE" if signal == "golden_cross" else "PE"
        side = Side.CE if side_name == "CE" else Side.PE

        quote = snap.quote(atm, side_name)
        if quote is None:
            return card(Verdict.SKIP, "no ATM leg on the signalled side", atm=atm, side=side_name)

        entry = quote.ltp
        if entry <= 0:
            return card(Verdict.SKIP, "leg has no tradeable price", atm=atm, side=side_name)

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
                t1=target,
                t2=target,
                t3=target,
                backup_sl=stop,
                r=entry - stop,
                spot_sl=None,
                method=f"sma_x({int(state.data['fast_seconds'])}/{int(state.data['slow_seconds'])})"
                f" bps({target_bps:.0f}/{stop_bps:.0f})",
                max_hold_seconds=state.data["max_hold_seconds"],
            ),
            degraded_inputs=feats.degraded_inputs,
            reasoning={
                "reason": f"{signal} on the {int(state.data['fast_seconds'])}s/"
                f"{int(state.data['slow_seconds'])}s spot means",
                "bucket": bucket,
                "sma_signal": signal,
                "sma_fast": fast,
                "sma_slow": slow,
                "gap_bps": round(gap_bps, 2),
                "entry": entry,
                "target": round(target, 4),
                "stop": round(stop, 4),
                "target_bps": target_bps,
                "stop_bps": stop_bps,
                "spread_bps": round(spread_bps, 1),
                "atm": atm,
                "side": side_name,
            },
            config_stamp=stamp,
            live_eligible=bool(state.data.get("paper_execute", False)),
        )

    def on_fill(self, fill: Fill, pos: Position, state: StrategyState) -> StrategyState:
        """Record the entry so the bucket and position guards hold.

        `Session` threads fills here after every order (docs/FINDINGS.md F-104).
        """
        del pos
        return state.with_(
            last_bucket=f"{fill.ts:%Y-%m-%d}T{fill.ts.hour:02d}:{(fill.ts.minute // 5) * 5:02d}",
            open_position=fill.side == "BUY",
        )


def build() -> SmaCrossover:
    """Factory for the registry."""
    return SmaCrossover()
