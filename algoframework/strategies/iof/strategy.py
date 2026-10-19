"""IOF v2 -- the `Strategy` plugin. A thin adapter over the ported `iof_v2`
engine (`pipeline.run_signal`), so cards match that working build's numbers.

Every 5-minute scan runs the full pipeline and drops the whole card into
`Decision.reasoning` -- all 12 signed dimension scores for both sides, the
cluster discount, tier, regime, anti-traps, risk flags, the conviction result,
the shadow weighted score and the native targets. `--signal-csv` renders it;
`--trace` prints it.

A trade is taken only on a **clean live signal** (`card["live"]` -- the full
checklist), and only in paper: it opens the fixed bracket of STRATEGY.md
Part 3.2 (`bracket_lots` of the chosen ATM leg, +Rs`bracket_target_rupees` /
-Rs`bracket_stop_rupees`). `live_eligible` follows the optional `paper_execute`
param; "strictly paper" holds regardless (cleared_modes, PaperBroker, disarmed
OrderManager).

Every threshold comes from `strategy_params.iof` (= iof_v2's params.yaml). The
strategy refuses to start until the blocks are present (F-109). It scores off
**Dhan's own IV/delta** from the chain (`atm_broker_greeks`), exactly as the
reference build does -- no BSM / `pricing:` block needed (docs/FINDINGS.md
F-112).
"""

from __future__ import annotations

from datetime import date
from typing import Any

from algoframework.core.contracts import (
    Candle as FwCandle,
)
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
from algoframework.core.contracts import (
    OptionQuote as FwQuote,
)
from algoframework.core.modes import Mode
from algoframework.features.base import FeatureFrame
from algoframework.strategies.base import SessionContext, StrategyBase, StrategyState

from . import models as M
from .params import require_iof_config
from .pipeline import run_signal

#: STRATEGY.md Part 3.2 paper-bracket defaults (not scoring params).
BRACKET_LOTS = 10
BRACKET_TARGET_RUPEES = 4.0
BRACKET_STOP_RUPEES = 10.0

#: Which strike the LADDER trades, relative to the ATM the engine scores on
#: (operator, 2026-09-27: "when we are monitoring data for signals we wanna use
#: ATM, but whenever we are trading we wanna use +1 -1 strikes"). Signed in
#: STEPS, per side. `atm` -- the operator's choice since 2026-10-06 (was `otm_1`,
#: before that `itm_1`) -- buys the strike nearest spot, the row scoring reads.
#: `otm_1` buys one step OUT of the money: cheaper per lot, lower delta.
#:
#: Scoring is untouched: `run_signal` still reads the ATM row for all 12
#: dimensions, the anti-traps and the native targets.
STRIKE_SELECTION = {
    "atm": {"CE": 0, "PE": 0},
    "itm_1": {"CE": -1, "PE": +1},
    "otm_1": {"CE": +1, "PE": -1},
}

_VERDICT = {
    "ENTER": Verdict.ENTER,
    "WATCH": Verdict.WATCH,
    "SKIP": Verdict.SKIP,
    "SIT_OUT": Verdict.SIT_OUT,
}
_AT_CODES = ("at1", "at2", "at3", "at4", "at6", "at7")


def _bucket(snap: Snapshot) -> str:
    ts = snap.ts
    return f"{ts:%Y-%m-%d}T{ts.hour:02d}:{(ts.minute // 5) * 5:02d}"


class IofStrategy(StrategyBase):
    """Intraday ATM index-option buyer on a volatility-expansion checklist."""

    name = "iof"
    version = "2.0.1"

    def required_features(self) -> FeatureRequirements:
        # `atm_broker_greeks` = Dhan's own IV/delta off the chain, which the
        # reference iof_v2 build uses (F-112). No BSM / pricing block needed.
        return FeatureRequirements(
            required=frozenset({"atm_strike", "atm_broker_greeks"}),
            optional={
                "atm_greeks": "BSM IV/greeks; used only if broker greeks are absent",
                "oi_concentration_atm": "D7's thin-chain guard uses the chain directly",
            },
        )

    def cleared_modes(self) -> frozenset[Mode]:
        return frozenset({Mode.PAPER})

    def on_session_start(self, ctx: SessionContext) -> StrategyState:
        cfg = require_iof_config(ctx.params, underlying=ctx.underlying, stamp=ctx.config_stamp)
        return StrategyState(
            data={
                "cfg": cfg,
                "underlying": ctx.underlying,
                "lot_size": ctx.lot_size,
                "config_stamp": ctx.config_stamp,
                "baselines": ctx.baselines,
                "bracket_lots": int(cfg.get("bracket_lots", BRACKET_LOTS)),
                "bracket_target": float(cfg.get("bracket_target_rupees", BRACKET_TARGET_RUPEES)),
                "bracket_stop": float(cfg.get("bracket_stop_rupees", BRACKET_STOP_RUPEES)),
                "paper_execute": bool(cfg.get("paper_execute", False)),
                "strike_selection": str(
                    dict(cfg.get("ladder") or {}).get("strike_selection", "atm")
                ),
                "strike_step": float(cfg["indices"][ctx.underlying].get("strike_step", 50.0)),
                "open_position": False,
                "last_bucket": None,
            }
        )

    # -- the strategy ---------------------------------------------------

    def evaluate(self, snap: Snapshot, feats: FeatureFrame, state: StrategyState) -> Decision:
        cfg = state.data["cfg"]
        stamp = str(state.data.get("config_stamp", ""))
        lot_size = int(state.data["lot_size"])
        bucket = _bucket(snap)

        iof_snap = self._to_iof_snapshot(snap, feats, state)
        if iof_snap is None:
            return self._card(
                Verdict.SKIP, {"bucket": bucket, "gate": "no_atm_chain"}, feats, stamp
            )

        card = run_signal(iof_snap, cfg)
        reasoning = _flatten_card(card, snap)
        reasoning["bucket"] = bucket

        if card.get("chosen"):
            leg, refusal = _resolve_trade_leg(
                snap,
                cfg,
                atm=iof_snap.atm_strike,
                side=card["chosen"]["side"],
                step=float(state.data["strike_step"]),
                selection=str(state.data["strike_selection"]),
            )
            if leg is not None:
                reasoning["trade_leg"] = leg
            else:
                reasoning["trade_leg_refused"] = refusal

        verdict_str = "SIT_OUT" if card.get("sit_out") else card.get("verdict", "SKIP")
        verdict = _VERDICT.get(verdict_str, Verdict.SKIP)

        if state.data.get("open_position") and card.get("verdict") == "ENTER":
            reasoning["suppressed"] = "position already open"
            return self._card(Verdict.WATCH, reasoning, feats, stamp)

        if not (card.get("live") and card.get("verdict") == "ENTER"):
            return self._card(verdict, reasoning, feats, stamp)

        chosen = card["chosen"]
        side_name = chosen["side"]
        q: M.OptionQuote = chosen["quote"]
        entry = q.ltp
        target = entry + state.data["bracket_target"]
        stop = entry - state.data["bracket_stop"]
        instrument = Instrument(
            security_id=q.security_id
            or f"{snap.underlying}-{int(iof_snap.atm_strike)}-{side_name}",
            symbol=f"{snap.underlying}-{int(iof_snap.atm_strike)}-{side_name}",
            underlying=snap.underlying,
            exchange_segment="NSE_FNO",
            instrument_type="OPTIDX",
            lot_size=lot_size,
            tick_size=0.05,
            expiry=q.expiry,
            strike=iof_snap.atm_strike,
            option_type=side_name,
        )
        reasoning["bracket"] = {
            "lots": state.data["bracket_lots"],
            "entry": entry,
            "target": round(target, 2),
            "stop": round(stop, 2),
        }
        return Decision(
            verdict=Verdict.ENTER,
            side=Side.CE if side_name == "CE" else Side.PE,
            instrument=instrument,
            size_lots=state.data["bracket_lots"],
            exit_plan=ExitPlan(
                t1=target,
                t2=target,
                t3=target,
                backup_sl=stop,
                r=state.data["bracket_stop"],
                spot_sl=None,
                method="paper_bracket",
                max_hold_seconds=None,
            ),
            degraded_inputs=feats.degraded_inputs,
            reasoning=reasoning,
            config_stamp=stamp,
            live_eligible=bool(state.data.get("paper_execute", False)),
        )

    def on_fill(self, fill: Fill, pos: Position, state: StrategyState) -> StrategyState:
        del pos
        return state.with_(
            open_position=fill.side == "BUY",
            last_bucket=f"{fill.ts:%Y-%m-%d}T{fill.ts.hour:02d}:{(fill.ts.minute // 5) * 5:02d}",
        )

    # -- adapters -----------------------------------------------------

    @staticmethod
    def _card(
        verdict: Verdict, reasoning: dict[str, Any], feats: FeatureFrame, stamp: str
    ) -> Decision:
        return Decision(
            verdict=verdict,
            side=None,
            instrument=None,
            size_lots=0,
            exit_plan=None,
            degraded_inputs=feats.degraded_inputs,
            reasoning=reasoning,
            config_stamp=stamp,
        )

    def _to_iof_snapshot(
        self, snap: Snapshot, feats: FeatureFrame, state: StrategyState
    ) -> M.Snapshot | None:
        cfg = state.data["cfg"]
        underlying = state.data["underlying"]
        atm = feats.get("atm_strike")
        if atm is None:
            return None
        idx_cfg = cfg["indices"][underlying]
        step = float(idx_cfg.get("strike_step", 50.0))

        greeks = feats.get("atm_broker_greeks") or feats.get("atm_greeks") or {}
        ce_g = greeks.get("ce", {}) if isinstance(greeks, dict) else {}
        pe_g = greeks.get("pe", {}) if isinstance(greeks, dict) else {}

        by_strike: dict[float, dict[str, M.OptionQuote]] = {}
        for (strike, opt), q in snap.chain.items():
            g = ce_g if opt == "CE" else pe_g if strike == atm else {}
            by_strike.setdefault(strike, {})[opt] = _quote(q, g)
        chain = tuple(
            M.ChainRow(strike=k, ce=v.get("CE"), pe=v.get("PE"))
            for k, v in sorted(by_strike.items())
        )
        atm_row = by_strike.get(atm, {})
        if "CE" not in atm_row or "PE" not in atm_row:
            return None

        baselines = _baselines(state.data.get("baselines"))
        expiry = atm_row["CE"].expiry
        dte = 0
        if isinstance(expiry, date):
            dte = (expiry - snap.ts.date()).days

        def legs(side: str) -> tuple[M.Candle, ...]:
            return tuple(_candle(c) for c in snap.candles.get(f"opt:{int(atm)}:{side}", ()))

        vix = M.num_or_zero(snap.vix)
        return M.Snapshot(
            index=underlying,
            taken_at=snap.ts,
            spot=snap.spot,
            chain=chain,
            atm_strike=atm,
            strike_step=step,
            dte=dte,
            vix=vix,
            baselines=baselines,
            option_candles_5m={(atm, "CE"): legs("CE"), (atm, "PE"): legs("PE")},
            index_candles_5m=tuple(_candle(c) for c in snap.candles.get("5m", ())),
            events=(),
            market_mode=snap.market_mode.value,
            expiry=expiry,
        )


def _resolve_trade_leg(
    snap: Snapshot,
    cfg: dict[str, Any],
    *,
    atm: float,
    side: str,
    step: float,
    selection: str,
) -> tuple[dict[str, Any] | None, str]:
    """The leg the ladder actually buys -- ATM offset by `selection`.

    Returns `(leg, "")` or `(None, reason)`. **Never falls back to the ATM leg**
    (operator, 2026-09-27): the whole point of the offset is to not trade ATM, so
    an unusable offset strike is a refusal, logged, not a quiet substitution.

    "No liquidity" was not defined by the operator. Rather than invent a
    threshold, this reuses the strategy's own `dq.price_lo/price_hi` bounds --
    the same test `_dq_check` already applies to the ATM legs (F-116).
    """
    offsets = STRIKE_SELECTION.get(selection)
    if offsets is None:
        return None, f"unknown ladder.strike_selection {selection!r}"
    strike = atm + offsets[side] * step
    q = snap.chain.get((strike, side))
    where = f"{int(strike)} {side} (ATM {int(atm)} {offsets[side]:+d} step)"
    if q is None:
        return None, f"no quote for {where}"
    if not q.security_id:
        return None, f"no security id for {where}"
    lo = float(cfg["dq"]["price_lo"])
    hi = float(cfg["dq"]["price_hi"])
    if not (lo <= q.ltp <= hi):
        return None, f"{where} ltp {q.ltp} outside dq price bounds [{lo}, {hi}]"
    return (
        {
            "strike": strike,
            "side": side,
            "security_id": q.security_id,
            "entry": q.ltp,
            "atm_strike": atm,
            "offset_steps": offsets[side],
            "selection": selection,
        },
        "",
    )


def _quote(q: FwQuote, greeks: dict[str, Any]) -> M.OptionQuote:
    z = M.num_or_zero
    return M.OptionQuote(
        ltp=q.ltp,
        prev_close=z(q.prev_close),
        oi=z(q.oi),
        oi_prev=z(q.oi_prev),
        bid=z(q.bid),
        ask=z(q.ask),
        bid_qty=z(q.bid_qty),
        ask_qty=z(q.ask_qty),
        volume=z(q.volume),
        iv=z(greeks.get("iv")),
        delta=z(greeks.get("delta")),
        security_id=q.security_id,
        expiry=q.expiry,
    )


def _candle(c: FwCandle) -> M.Candle:
    return M.Candle(
        o=c.open,
        h=c.high,
        low=c.low,
        c=c.close,
        volume=M.num_or_zero(c.volume),
        ts=c.ts_close,
    )


def _baselines(b: Any) -> M.Baselines:
    if b is None:
        return M.Baselines(regime="B", regime_locked=False)
    z = M.num_or_zero
    regime = getattr(b, "regime", None)
    return M.Baselines(
        iv_base_ce=z(getattr(b, "iv_base_ce", None)),
        iv_base_pe=z(getattr(b, "iv_base_pe", None)),
        base_late=bool(getattr(b, "base_late", False)),
        vix_base=z(getattr(b, "vix_base", None)),
        vix_prev=z(getattr(b, "vix_prev", None)),
        hv30=z(getattr(b, "hv30", None)),
        y_high=z(getattr(b, "y_high", None)),
        y_low=z(getattr(b, "y_low", None)),
        y_close=z(getattr(b, "y_close", None)),
        regime=regime if regime is not None else "B",
        regime_locked=regime is not None,
    )


def _flatten_card(card: dict[str, Any], snap: Snapshot) -> dict[str, Any]:
    """Card dict -> the flat reasoning keys the CSV / trace / DB expect."""
    out: dict[str, Any] = {
        "verdict": card.get("verdict"),
        "sit_out": card.get("sit_out", False),
        "live": card.get("live", False),
        "lots": card["lots"],
        "regime": card.get("regime"),
        "regime_shadow_intraday": card.get("regime_shadow_intraday"),
        "tier": card.get("tier"),
        "pcr": card.get("pcr"),
        "dte": card.get("dte"),
        "vix_chg": card.get("vix_chg"),
        "avg_atm_iv_chg": card.get("avg_atm_iv_chg"),
        "weighted_adj": card.get("weighted_adj"),
        "risk_flags": card.get("risk_flags", []),
        "flags": card.get("flags", []),
        "reasons_text": card.get("reasons", []),
        "market_mode": card.get("market_mode"),
        "dq_flags": card.get("dq_flags", []),
        "side_spread": card.get("side_spread"),
        "spread_rule_fired": card.get("spread_rule_fired", False),
        "dominance_rule_fired": card.get("dominance_rule_fired", False),
        "atm_strike": card.get("atm_strike"),
        "entry_ref": card.get("entry_ref"),
    }
    at = card.get("at", {})
    out["anti_traps"] = [c.upper() for c in _AT_CODES if at.get(c)]
    out["at7_dislocation_pct"] = at.get("at7_dislocation_pct")

    sides = card.get("sides_detail", {})
    for name, sr in sides.items():
        out[f"scores_{name}"] = dict(sr["scores"])
        out[f"raw_{name}"] = sr["raw"]
        out[f"cluster_discount_{name}"] = sr["cluster_disc"]
        out[f"adj_{name}"] = sr["adj"]
        out[f"hard_skips_{name}"] = list(sr["hard_skips"])
        out[f"notes_{name}"] = dict(sr["notes"])

    chosen = card.get("chosen")
    if chosen:
        out["side"] = chosen["side"]
        out["chosen_scores"] = dict(chosen["scores"])
        out["raw_score"] = chosen["raw"]
        out["cluster_discount"] = chosen["cluster_disc"]
        out["adj"] = chosen["adj"]
        out["iv_chg"] = chosen["iv_chg"]
        out["vol_velocity"] = chosen["vol_velocity"]
        out["move_pct"] = chosen["move_pct"]

    tgt = card.get("targets")
    if tgt:
        out["targets"] = tgt
    if not chosen and card.get("reasons"):
        out["gate"] = card["reasons"][0]
    del snap
    return out


def build() -> IofStrategy:
    return IofStrategy()
