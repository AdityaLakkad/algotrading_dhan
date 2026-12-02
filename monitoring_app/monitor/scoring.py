"""IOF scoring, re-implemented for the monitor.

Same rules as the IOF strategy (STRATEGY.md Part 2) and every threshold is read
from the same `strategy_params.iof` block, but this is its own code: nothing
here imports `algoframework`. `tests/test_parity.py` feeds identical inputs to
both and asserts the verdicts match, so the two cannot drift silently.

Pure: no I/O, no clock. Time is `view.now`. `evaluate_async` only fans the
independent pieces out concurrently; the maths is the same as `evaluate`.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import time
from itertools import pairwise
from typing import Any

from .models import Bar, Leg, MarketView

Cfg = dict[str, Any]
SIDES = ("CE", "PE")
DIMS = ("d1", "d2", "d3", "d4", "d5", "d6", "d7", "d8", "d9", "d10", "d11", "d12")

DIM_LABELS = {
    "d1": "IV change",
    "d2": "OI build-up",
    "d3": "Liquidity",
    "d4": "PCR agreement",
    "d5": "LTP change",
    "d6": "Delta band",
    "d7": "Max-pain / PCR",
    "d8": "Regime + time",
    "d9": "Own candles",
    "d10": "Greeks",
    "d11": "Spot momentum",
    "d12": "VRP",
}


def _hhmm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def _pct(now: float, base: float) -> float:
    return 0.0 if base <= 0 else (now - base) / base * 100.0


def _z(v: float | None) -> float:
    return 0.0 if v is None else float(v)


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Dim:
    score: int
    note: str
    veto: str | None = None


@dataclass(slots=True)
class SideResult:
    side: str
    leg: Leg
    dims: dict[str, Dim]
    iv_chg: float
    vol_velocity: float
    move_pct: float
    dirmove: float
    broke_high: bool
    broke_low: bool
    at1: bool
    raw: int = 0
    discount: int = 0
    discount_notes: list[str] = field(default_factory=list)

    @property
    def adj(self) -> int:
        return self.raw + self.discount

    @property
    def vetoes(self) -> list[str]:
        return [d.veto for d in self.dims.values() if d.veto]

    @property
    def scores(self) -> dict[str, int]:
        return {k: d.score for k, d in self.dims.items()}


# ---------------------------------------------------------------------------
# Chain-wide features
# ---------------------------------------------------------------------------


def only_closed(bars: tuple[Bar, ...]) -> tuple[Bar, ...]:
    """The last bar is treated as forming and ignored; fewer than two -> none."""
    return bars[:-1] if len(bars) >= 2 else ()


def put_call_ratio(chain: dict[float, dict[str, Leg]]) -> float:
    ce = sum(legs["CE"].oi for legs in chain.values() if "CE" in legs)
    pe = sum(legs["PE"].oi for legs in chain.values() if "PE" in legs)
    if ce <= 0:
        return 1.0 if pe <= 0 else 9.99
    return pe / ce


def max_pain_strike(chain: dict[float, dict[str, Leg]]) -> float:
    strikes = sorted(chain)
    if not strikes:
        return 0.0
    best_k, best = 0.0, math.inf
    for k in strikes:
        pay = 0.0
        for s in strikes:
            legs = chain[s]
            if "CE" in legs and k > s:
                pay += legs["CE"].oi * (k - s)
            if "PE" in legs and k < s:
                pay += legs["PE"].oi * (s - k)
        if pay < best:
            best, best_k = pay, k
    return best_k


def oi_concentration(chain: dict[float, dict[str, Leg]], strike: float, side: str, step: float) -> float:
    def oi_at(k: float) -> float | None:
        legs = chain.get(k)
        if legs is None:
            return None
        leg = legs.get(side)
        return leg.oi if leg else None

    own = _z(oi_at(strike))
    neighbours = [v for d in (-2, -1, 1, 2) if (v := oi_at(strike + d * step)) is not None and v > 0]
    if len(neighbours) < 2:
        return 1.0
    avg = sum(neighbours) / len(neighbours)
    return 1.0 if avg <= 0 else own / avg


def volume_velocity(bars: tuple[Bar, ...], n: int = 5) -> float:
    cl = only_closed(bars)
    if len(cl) < n + 1:
        return 0.0
    mean = sum(b.volume for b in cl[-(n + 1) : -1]) / n
    return 0.0 if mean <= 0 else cl[-1].volume / mean


def hv30(daily_closes: tuple[float, ...]) -> float | None:
    closes = list(daily_closes[-31:])
    if len(closes) < 15:
        return None
    rets = [math.log(b / a) for a, b in pairwise(closes) if a > 0 and b > 0]
    if len(rets) < 2:
        return None
    mu = sum(rets) / len(rets)
    var = sum((r - mu) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(var) * math.sqrt(252) * 100.0


def oi_change_pct(oi: float, oi_prev: float, guard: Cfg) -> float:
    """OI change % with the zero/thin-base guard."""
    if oi_prev <= 0:
        if oi > 0 and oi >= guard["zero_base_min_doi_abs"]:
            return 100.0
        return 0.0
    raw = (oi - oi_prev) / oi_prev * 100.0
    if oi_prev < guard["min_oi_base"]:
        if abs(oi - oi_prev) < guard["min_doi_abs"]:
            return 0.0
        cap = float(guard["zero_base_cap"]) * 100.0
        return float(max(-cap, min(cap, raw)))
    return raw


def classify_regime(avg_iv_chg: float, vix: float, vix_prev: float, broke: bool, cfg: Cfg) -> str:
    rc = cfg["regime"]
    vchg = _pct(vix, vix_prev)
    if avg_iv_chg <= rc["crush_iv_chg_pct"] or vchg <= rc["crush_vix_chg_pct"]:
        return "C"
    expanding = vix > rc["expand_vix_min"]
    if rc.get("expand_require_vix_rising", True):
        expanding = expanding and vchg > 0
    if rc.get("expand_require_range_break", True):
        expanding = expanding and broke
    return "A" if expanding else "B"


# ---------------------------------------------------------------------------
# The twelve dimensions. Each takes a small context dict so they are
# independent callables that can be scheduled in any order.
# ---------------------------------------------------------------------------


def dim_iv_change(c: dict[str, Any]) -> Dim:
    b, x = c["cfg"]["dims"]["d1"], c["iv_chg"]
    for key, score in (("b5", 5), ("b4", 4), ("b3", 3), ("b2", 2), ("b1", 1)):
        if (x > b[key]) if key == "b5" else (x >= b[key]):
            return Dim(score, f"iv_chg {x:+.1f}%")
    return Dim(0, f"iv_chg {x:+.1f}% crush", "d1_iv_crush")


def dim_oi_buildup(c: dict[str, Any]) -> Dim:
    """D2 plus the AT1 cap (a falling price with a strong build-up label)."""
    cfg, leg = c["cfg"], c["leg"]
    b = cfg["dims"]["d2"]
    dltp = leg.ltp_chg_pct
    doi = oi_change_pct(leg.oi, leg.oi_prev, cfg["oi_guard"])
    # The monitor always scores the ATM strike, so the strike is 0 steps away.
    steps_away = 0.0
    veto = None
    if dltp >= 0 and doi >= 0:
        if steps_away <= b["near_steps"] and dltp > 0:
            s, note = 4, "LONG_BUILDUP(near)"
        elif steps_away <= b["mid_steps"]:
            s, note = 3, "LONG_BUILDUP(mid)"
        else:
            s, note = 2, "LONG_BUILDUP(far)"
    elif dltp >= 0:
        s, note = 3, "SHORT_COVERING(capped)"
    elif doi >= 0:
        s, note = 0, "SHORT_BUILDUP"
    else:
        s, note, veto = -1, "LONG_UNWINDING", "d2_long_unwinding"
    if veto is None and leg.ask_bid_ratio > b["dom_cap_ratio"]:
        s = min(s, b["dom_cap_score"])
        note += "+DOM_cap"
    if dltp < 0 and s >= 3:  # AT1
        s = min(s, 2)
        note += "+AT1cap"
    return Dim(s, note, veto)


def dim_liquidity(c: dict[str, Any]) -> Dim:
    b, leg = c["cfg"]["dims"]["d3"], c["leg"]
    for tier, score, note in (("t3", 3, "deep"), ("t2", 2, "good"), ("t1", 1, "ok")):
        if leg.oi >= b[tier]["oi"] and leg.volume >= b[tier]["vol"]:
            return Dim(score, note)
    if leg.oi >= b["stale"]["oi"] and leg.volume < b["stale"]["vol_below"]:
        return Dim(-1, "stale OI, no volume", "d3_stale_oi")
    return Dim(0, "illiquid", "d3_illiquid")


def dim_pcr_agreement(c: dict[str, Any]) -> Dim:
    pcr = c["pcr"]
    agrees = pcr < 1.0 if c["side"] == "CE" else pcr > 1.0
    return Dim(int(agrees), f"pcr {pcr:.2f}")


def dim_ltp_change(c: dict[str, Any]) -> Dim:
    b, leg = c["cfg"]["dims"]["d5"], c["leg"]
    x = leg.ltp_chg_pct
    if x > b["b3"]:
        if leg.volume >= b["thin_vol"]:
            return Dim(3, f"ltp {x:+.1f}%")
        return Dim(b["thin_cap"], f"ltp {x:+.1f}% (thin vol)")
    if x >= b["b2"]:
        return Dim(2, f"ltp {x:+.1f}%")
    if x >= b["b1"]:
        return Dim(1, f"ltp {x:+.1f}%")
    return Dim(0, f"ltp {x:+.1f}%")


def dim_delta_band(c: dict[str, Any]) -> Dim:
    b = c["cfg"]["dims"]["d6"]
    d = abs(c["leg"].delta)
    if b["full_lo"] <= d <= b["full_hi"]:
        return Dim(2, f"|delta| {d:.2f}")
    if b["half_lo"] <= d <= b["half_hi"]:
        return Dim(1, f"|delta| {d:.2f}")
    return Dim(0, f"|delta| {d:.2f}")


def dim_maxpain_pcr(c: dict[str, Any]) -> Dim:
    cfg, v, side, pcr = c["cfg"], c["view"], c["side"], c["pcr"]
    b = cfg["dims"]["d7"]
    if v.now.time() < _hhmm(b["switch_time"]):
        g = b["guard"]
        live_ce = sum(1 for legs in v.chain.values() if "CE" in legs and legs["CE"].oi > 0)
        live_pe = sum(1 for legs in v.chain.values() if "PE" in legs and legs["PE"].oi > 0)
        if min(live_ce, live_pe) < g["min_live_strikes_per_side"]:
            return Dim(0, "max_pain unavailable (thin chain guard)")
        mp = c["max_pain"]
        if v.spot <= 0 or mp <= 0:
            return Dim(0, "max_pain unavailable")
        conc = oi_concentration(v.chain, mp, side, v.step)
        if conc > g["conc_cap"]:
            return Dim(0, f"max_pain unreliable (conc {conc:.1f})")
        diff = (mp - v.spot) / v.spot * 100.0
        if side == "PE":
            diff = -diff
        if diff < 0:
            return Dim(-3, f"mp {mp:.0f} diff {diff:+.2f}% wrong side")
        pn = b["prenoon"]
        if diff <= pn["b3"]:
            return Dim(3, f"mp {mp:.0f} diff {diff:+.2f}%")
        if diff <= pn["b1"]:
            return Dim(1, f"mp {mp:.0f} diff {diff:+.2f}%")
        if diff <= pn["bm1"]:
            return Dim(-1, f"mp {mp:.0f} diff {diff:+.2f}%")
        return Dim(-3, f"mp {mp:.0f} diff {diff:+.2f}% far")
    bands = b["ce_pcr"] if side == "CE" else b["pe_pcr"]
    for key, score in (("b3", 3), ("b2", 2), ("b1", 1), ("b0", 0)):
        hit = pcr >= bands[key] if side == "CE" else pcr <= bands[key]
        if hit:
            return Dim(score, f"pcr {pcr:.2f}")
    return Dim(-1, f"pcr {pcr:.2f}")


def dim_regime_time(c: dict[str, Any]) -> Dim:
    b, regime = c["cfg"]["dims"]["d8"], c["regime"]
    t = c["view"].now.time()
    if t >= _hhmm(b["late_override_time"]):
        return Dim(-1, "late session override")
    if regime == "C":
        return Dim(b["c_noon"] if t >= _hhmm(b["c_noon_time"]) else b["c_base"], "regime C")
    if regime == "A":
        return Dim(b["a_score"], "regime A")
    for cut, score, note in (
        ("b_t1", "b_s1", "regime B early"),
        ("b_t2", "b_s2", "regime B mid"),
        ("b_t3", "b_s3", "regime B late-morning"),
    ):
        if t < _hhmm(b[cut]):
            return Dim(b[score], note)
    return Dim(b["b_s0"], "regime B afternoon")


def _candle_kind(bar: Bar, neutral: float) -> str:
    if bar.body_ratio < neutral:
        return "N"
    return "G" if bar.green else ("R" if bar.red else "N")


def dim_own_candles(c: dict[str, Any]) -> Dim:
    b, side, v = c["cfg"]["dims"]["d9"], c["side"], c["view"]
    cl = only_closed(c["bars"])
    if len(cl) < 2:
        mv = c["move_pct"] if side == "CE" else -c["move_pct"]
        if mv > b["proxy_move"]:
            return Dim(1, "no candles: spot proxy +")
        if mv < -b["proxy_move"]:
            return Dim(-1, "no candles: spot proxy -")
        return Dim(0, "no candles: spot proxy 0")
    a, z = cl[-2], cl[-1]
    pair = _candle_kind(a, b["body_neutral"]) + _candle_kind(z, b["body_neutral"])
    if pair == "RR":
        return Dim(-2, "RR", "d9_bearish_candles")
    if pair == "GG":
        rising = z.volume > a.volume
        s, note = (2 if rising else 1), f"GG vol{'+' if rising else '='}"
    elif pair in ("NG", "GN"):
        s, note = 1, pair
    elif pair == "RG":
        s, note = 0, pair
    elif pair.endswith("R"):
        s, note = -1, pair
    else:
        s, note = 0, pair + " mixed"
    lb = b["retrace_lookback"]
    pre = cl[-(2 + lb) : -2]
    if len(pre) == lb and all(x.red for x in pre):
        s -= 1
        note += "+retrace"
    if c["vol_velocity"] < b["vv_cap_below"]:
        s = min(s, b["vv_cap_score"])
    if v.dte <= b["dte_cap"]:
        s = min(s, b["dte_cap_score"])
    return Dim(max(b["clamp_lo"], min(b["clamp_hi"], s)), note)


def dim_greeks(c: dict[str, Any]) -> Dim:
    b, v, ivc = c["cfg"]["dims"]["d10"], c["view"], c["iv_chg"]
    t = v.now.time()
    vega = 1 if ivc >= b["vega_ok"] else (0 if ivc >= b["vega_bad"] else -1)
    if v.dte <= b["theta_dte_bad"] or t >= _hhmm(b["theta_late"]):
        theta = -1
    elif v.dte >= b["theta_dte_good"] and t < _hhmm(b["theta_good_before"]):
        theta = 1
    else:
        theta = 0
    # Scored strike is the ATM strike itself -> distance 0 when spot is known.
    dist = 0.0 if v.spot > 0 else 99.0
    gamma = 1 if dist <= b["gamma_near_pct"] else (0 if dist <= b["gamma_mid_pct"] else -1)
    note = f"v{vega:+d} t{theta:+d} g{gamma:+d}"
    if vega == -1 and theta == -1:
        return Dim(vega + theta + gamma, note + " hostile", "d10_greeks_hostile")
    return Dim(vega + theta + gamma, note)


def dim_spot_momentum(c: dict[str, Any]) -> Dim:
    side, thr, dm = c["side"], c["d11_threshold"], c["dirmove"]
    broke = c["broke_high"] if side == "CE" else c["broke_low"]
    if broke and dm >= thr:
        return Dim(2, f"breakout {dm:+.2f}%")
    if dm >= 0.1:
        return Dim(1, f"with-trend {dm:+.2f}%")
    if dm <= -thr:
        return Dim(-2, f"strong against {dm:+.2f}%")
    if dm <= -0.1:
        return Dim(-1, f"against {dm:+.2f}%")
    return Dim(0, f"flat {dm:+.2f}%")


def dim_vrp(c: dict[str, Any]) -> Dim:
    b, vix, hv = c["cfg"]["dims"]["d12"], c["view"].vix, c["hv30"]
    if hv <= 0 or vix <= 0:
        return Dim(0, "vrp unavailable -> neutral")
    vrp = vix - hv
    if vrp <= b["b2"]:
        return Dim(2, f"vrp {vrp:+.1f}")
    if vrp <= b["b1"]:
        return Dim(1, f"vrp {vrp:+.1f}")
    if vrp <= b["b0"]:
        return Dim(0, f"vrp {vrp:+.1f}")
    return Dim(-1, f"vrp {vrp:+.1f} expensive")


DIMENSIONS: dict[str, Callable[[dict[str, Any]], Dim]] = {
    "d1": dim_iv_change,
    "d2": dim_oi_buildup,
    "d3": dim_liquidity,
    "d4": dim_pcr_agreement,
    "d5": dim_ltp_change,
    "d6": dim_delta_band,
    "d7": dim_maxpain_pcr,
    "d8": dim_regime_time,
    "d9": dim_own_candles,
    "d10": dim_greeks,
    "d11": dim_spot_momentum,
    "d12": dim_vrp,
}


def cluster_discount(scores: dict[str, int], cfg: Cfg) -> tuple[int, list[str]]:
    dm, cl = cfg["dims"]["dim_max"], cfg["clusters"]
    total, notes = 0, []
    n = sum(1 for d in cl["volatility"]["dims"] if scores[d] >= dm[d])
    for need, disc in cl["volatility"]["rules"]:
        if n >= need:
            total += disc
            notes.append(f"vol_cluster n={n} {disc}")
            break
    for grp in ("flow", "momentum"):
        if all(scores[d] >= dm[d] for d in cl[grp]["dims"]):
            total += cl[grp]["all_max_discount"]
            notes.append(f"{grp}_cluster {cl[grp]['all_max_discount']}")
    return total, notes


# ---------------------------------------------------------------------------
# Per-side scoring
# ---------------------------------------------------------------------------


def side_context(side: str, v: MarketView, market: dict[str, Any], cfg: Cfg) -> dict[str, Any]:
    b = market["base"]
    leg = v.chain[v.atm][side]
    iv_base = b["iv_base_ce"] if side == "CE" else b["iv_base_pe"]
    move = _pct(v.spot, b["y_close"])
    bars = v.leg_bars.get(side, ())
    return {
        "cfg": cfg,
        "view": v,
        "side": side,
        "leg": leg,
        "iv_chg": _pct(leg.iv, iv_base),
        "move_pct": move,
        "dirmove": move if side == "CE" else -move,
        "broke_high": v.spot > b["y_high"] > 0,
        "broke_low": b["y_low"] > 0 and v.spot < b["y_low"],
        "bars": bars,
        "vol_velocity": volume_velocity(bars),
        "d11_threshold": cfg["indices"][v.index]["d11_threshold_pct"],
        "hv30": b["hv30"],
        **market,
    }


def finish_side(ctx: dict[str, Any], dims: dict[str, Dim], cfg: Cfg) -> SideResult:
    r = SideResult(
        side=ctx["side"],
        leg=ctx["leg"],
        dims={k: dims[k] for k in DIMS},
        iv_chg=round(ctx["iv_chg"], 2),
        vol_velocity=round(ctx["vol_velocity"], 2),
        move_pct=round(ctx["move_pct"], 3),
        dirmove=round(ctx["dirmove"], 3),
        broke_high=ctx["broke_high"],
        broke_low=ctx["broke_low"],
        at1="+AT1cap" in dims["d2"].note,
    )
    r.raw = sum(r.scores.values())
    r.discount, r.discount_notes = cluster_discount(r.scores, cfg)
    return r


def score_side(side: str, v: MarketView, market: dict[str, Any], cfg: Cfg) -> SideResult:
    ctx = side_context(side, v, market, cfg)
    return finish_side(ctx, {k: fn(ctx) for k, fn in DIMENSIONS.items()}, cfg)


# ---------------------------------------------------------------------------
# Market-level gates
# ---------------------------------------------------------------------------


def event_gate(v: MarketView, cfg: Cfg) -> tuple[list[str], bool, bool]:
    fatal, near, sit = [], False, False
    win = cfg["events"]["timed_block_min"]
    for ev in v.events:
        if ev.get("scope") == "budget":
            fatal.append("budget_day: engine vetoes option buying")
            sit = True
        ma = ev.get("minutes_ahead")
        if ma is not None and 0 <= ma <= win:
            fatal.append(f"event_within_{win}min: {ev.get('name', '?')}")
        near = True
    return fatal, near, sit


def data_quality(v: MarketView, event_near: bool, pcr: float, cfg: Cfg) -> tuple[list[str], list[str]]:
    dq = cfg["dq"]
    fatal: list[str] = []
    flags: list[str] = []
    row = v.chain.get(v.atm, {})
    ce, pe = row.get("CE"), row.get("PE")
    if ce is None or pe is None:
        return (["dq_missing_atm_ce"] if ce is None else []) + (
            ["dq_missing_atm_pe"] if pe is None else []
        ), flags
    for name, leg in (("ce", ce), ("pe", pe)):
        if leg.iv > dq["iv_anomaly_pct"] and not event_near:
            fatal.append(f"dq_iv_anomaly_{name}")
        if not (dq["price_lo"] <= leg.ltp <= dq["price_hi"]):
            fatal.append(f"dq_price_bounds_{name}")
    n = dq["wrong_expiry_steps"]
    near_strikes = {v.atm + i * v.step for i in range(-n, n + 1)}
    tot = sum(leg.oi for k, legs in v.chain.items() if k in near_strikes for leg in legs.values())
    if tot <= 0:
        fatal.append("dq_wrong_expiry")
    if ce.ltp + pe.ltp < dq["straddle_parity_pct_of_spot"] / 100.0 * v.spot:
        fatal.append("dq_straddle_parity")
    if pcr > dq["pcr_conflict"]:
        flags.append("dq_pcr_conflict")
    return fatal, flags


def market_features(v: MarketView, cfg: Cfg) -> dict[str, Any]:
    """Baseline coercion, regime, PCR and max pain -- shared by both sides."""
    bl = v.baseline
    base = {
        k: _z(getattr(bl, k, None) if bl else None)
        for k in ("iv_base_ce", "iv_base_pe", "vix_base", "vix_prev", "hv30", "y_high", "y_low", "y_close")
    }
    locked_regime = bl.regime if bl and bl.regime is not None else None
    row = v.chain.get(v.atm, {})
    avg_iv_chg = 0.0
    if "CE" in row and "PE" in row:
        avg_iv_chg = (_pct(row["CE"].iv, base["iv_base_ce"]) + _pct(row["PE"].iv, base["iv_base_pe"])) / 2
    broke = (v.spot > base["y_high"] > 0) or (base["y_low"] > 0 and v.spot < base["y_low"])
    shadow = classify_regime(avg_iv_chg, v.vix, base["vix_prev"], broke, cfg)
    regime = locked_regime if locked_regime is not None else shadow
    panic = locked_regime is not None and v.vix > cfg["regime"]["panic_override_vix"]
    if panic:
        regime = shadow
    return {
        "base": base,
        "regime": regime,
        "regime_locked": locked_regime is not None,
        "regime_shadow": shadow,
        "panic_override": panic,
        "avg_iv_chg": avg_iv_chg,
        "vix_chg": _pct(v.vix, base["vix_prev"]),
        "broke_range": broke,
        "pcr": put_call_ratio(v.chain),
        "max_pain": max_pain_strike(v.chain),
    }


# ---------------------------------------------------------------------------
# Decision
# ---------------------------------------------------------------------------


def tier_of(d1: int, d2: int, cfg: Cfg) -> str:
    t = cfg["tiers"]
    if d1 >= t["t1"]["d1_min"] and d2 >= t["t1"]["d2_min"]:
        return "T1"
    return "T2" if d1 + d2 >= t["t2_sum_min"] else "T3"


def decision_band(adj: float, tier: str, cfg: Cfg) -> tuple[str, int]:
    if tier == "T3":
        return "SKIP", 0
    table = cfg["tiers"]["table"]
    for i, (lo, hi, verdict, lots_t1, lots_t2) in enumerate(table):
        upper_ok = adj <= hi if i == 0 else adj < table[i - 1][0]
        if lo <= adj and upper_ok:
            return verdict, (lots_t1 if tier == "T1" else lots_t2)
    return "SKIP", 0


def context_flags(v: MarketView, regime: str, move: float, vchg: float, broke: bool, d3: int, cfg: Cfg) -> dict[str, Any]:
    cc = cfg["context"]
    t = v.now.time()
    if t < _hhmm(cc["opening_before"]):
        phase = "opening"
    elif _hhmm(cc["midday_from"]) <= t < _hhmm(cc["closing_from"]):
        phase = "midday"
    elif t >= _hhmm(cc["closing_from"]):
        phase = "closing_session"
    else:
        phase = "primary"
    f: dict[str, Any] = {"phase": phase}
    if v.dte == 0:
        f["expiry_day"] = True
    elif v.dte == 1:
        f["expiry_t1"] = True
    elif 2 <= v.dte <= 5:
        f["expiry_week"] = True
    if regime == "C":
        f["regime_c_crush"] = True
    if v.vix > cc["vix_panic"]:
        f["vix_panic"] = True
    if move <= cc["risk_off_move"] and vchg > 0:
        f["risk_off"] = True
    if broke or abs(move) >= cfg["indices"][v.index]["d11_threshold_pct"]:
        f["trending"] = True
    elif abs(move) < cc["range_bound_move"]:
        f["range_bound"] = True
    if v.events:
        f["event_near"] = True
    if d3 <= 1:
        f["thin_liquidity"] = True
    if phase == "closing_session":
        f["closing_session"] = True
    return f


def shadow_weighted(scores: dict[str, int], flags: set[str], disc: int, cfg: Cfg) -> tuple[float, list[str]]:
    wc, dm = cfg["weights"], cfg["dims"]["dim_max"]
    w = dict.fromkeys(dm, 1.0)
    fired = []
    for flag in flags:
        prof = wc["profiles"].get(flag)
        if prof:
            fired.append(flag)
            for d, m in prof.items():
                w[d] *= m
    w = {d: max(wc["clamp_lo"], min(wc["clamp_hi"], x)) for d, x in w.items()}
    den = sum(w[d] * dm[d] for d in dm)
    if den <= 0:
        return 0.0, fired
    return round(sum(w[d] * scores[d] for d in dm) / den * 33.0 + disc, 1), fired


def premium_dislocation(opt: tuple[Bar, ...], idx: tuple[Bar, ...], delta: float, cfg: Cfg) -> tuple[bool, float | None]:
    oc, ic = only_closed(opt), only_closed(idx)
    if len(oc) < 2 or len(ic) < 2:
        return False, None
    o0, o1 = oc[-2], oc[-1]
    if o1.ts is not None and ic[-1].ts is not None:
        by_ts = {b.ts: b for b in ic}
        i0, i1 = by_ts.get(o0.ts), by_ts.get(o1.ts)
        if i0 is None or i1 is None:
            return False, None
    else:
        i0, i1 = ic[-2], ic[-1]
    if o0.c <= 0:
        return False, None
    pct = ((o1.c - o0.c) - delta * (i1.c - i0.c)) / o0.c * 100.0
    return pct <= cfg["antitrap"]["at7"]["dislocation_fire_pct"], round(pct, 2)


def native_targets(entry: float, straddle: float, gain_pct: float, v: MarketView, bars: tuple[Bar, ...], d11: int, side: str, base: dict[str, float], cfg: Cfg) -> dict[str, Any]:
    tc = cfg["targets"]
    st = tc["straddle"]
    if v.now.time() < _hhmm(st["before"]) and entry < st["entry_max"] and gain_pct < st["gain_max_pct"] and straddle > 0:
        f = st["fracs"]
        t1, t2, t3 = (entry + straddle * x for x in f[:3])
        method = "STRADDLE"
    else:
        n = tc["candle"]["n_closed"]
        cl = only_closed(bars)[-n:]
        if len(cl) == n:
            if sum(x.body_ratio for x in cl) / n < tc["candle"]["body_thresh"]:
                unit = sum(x.body for x in cl) / n * tc["candle"]["body_mult"]
                method = "CANDLE(body)"
            else:
                unit = sum(x.rng for x in cl) / n
                method = "CANDLE"
            m = tc["candle"]["mults"]
            t1, t2, t3 = entry + unit * m[0], entry + unit * m[1], entry + unit * m[2]
        else:
            t1 = t2 = t3 = entry
            method = "FLOOR"
    sl = entry * (tc["backup_sl"]["dte_ge3"] if v.dte >= 3 else tc["backup_sl"]["dte_le2"])
    r = entry - sl
    if t1 > tc["conservative_cap_mult"] * (entry + r):
        t1 = entry + r
    fl = tc["floors"]
    t1 = max(t1, entry + max(fl["t1"][0], entry * fl["t1"][1] / 100.0))
    t2 = max(t2, entry + max(fl["t2"][0], entry * fl["t2"][1] / 100.0))
    t3 = max(t3, entry + max(fl["t3"][0], entry * fl["t3"][1] / 100.0))
    t1 = max(t1, entry + math.ceil(tc["net_floor_rs"] / cfg["indices"][v.index]["lot_size"]))
    t2 = max(t2, t1 + tc["ordering_eps"])
    t3 = max(t3, t2 + tc["ordering_eps"])
    if d11 == 2:
        spot_sl, basis = (base["y_high"] if side == "CE" else base["y_low"]), "y_extreme"
    else:
        k = tc["spot_sl_pct"] / 100.0
        spot_sl, basis = (v.spot * (1 - k) if side == "CE" else v.spot * (1 + k)), "pct"
    return {
        "method": method,
        "t1": round(t1, 2),
        "t2": round(t2, 2),
        "t3": round(t3, 2),
        "sl": round(sl, 2),
        "r": round(r, 2),
        "spot_sl": round(spot_sl, 2),
        "spot_sl_basis": basis,
    }


def human_decision(verdict: str, live: bool, sit_out: bool) -> str:
    """TAKE / LOG-ONLY / WATCH / SKIP only (operator, 2026-11-13): a regime-C or
    event sit-out is shown as SKIP, which is its verdict anyway; the card keeps
    `sit_out` and `regime` so it can still be told apart."""
    del sit_out
    if verdict == "ENTER":
        return "TAKE" if live else "LOG-ONLY"
    return verdict if verdict == "WATCH" else "SKIP"


def hard_skip_dip(better: SideResult, other: SideResult, regime: str, v: MarketView, cfg: Cfg,
                  reasons: list[str]) -> dict[str, Any] | None:
    """Hard-skip override, 5m dip entry (operator, 2026-10-23, F-123). Only
    reached when BOTH sides hard-skipped. Arms a dip watch on the higher-adj
    side; the books buy on a tick when the traded strike's LTP has fallen more
    than min_fall_rupees over lookback_s. Never d3_illiquid; anti-traps, AT4 and
    regime C block it. The card's verdict is not changed."""
    hr = cfg.get("hard_skip_dip_rule") or {}
    if not hr.get("enabled"):
        return None
    spread = abs(better.adj - other.adj)
    if spread < float(hr["min_spread"]) or better.adj <= float(hr["min_side_score"]):
        return None
    tag = f"dip rule {better.side} adj={better.adj} / {other.side} adj={other.adj}"
    banned = sorted(set(better.vetoes) & set(hr["never_override"]))
    if banned:
        reasons.append(f"{tag} not armed: {','.join(banned)} is never overridden")
        return None
    sc, a = better.scores, cfg["antitrap"]
    at7, _ = premium_dislocation(v.leg_bars.get(better.side, ()), v.index_bars, better.leg.delta, cfg)
    blocks = [name for name, hit in (
        ("regime C", regime == "C"),
        ("AT1", better.at1),
        ("AT2", sc["d9"] < 1),
        ("AT3", abs(better.move_pct) <= a["at3_move_pct"] and sc["d11"] == 0),
        ("AT4", sc["d1"] >= a["at4_d1_min"] and abs(better.dirmove) < a["at4_dirmove_pct"]),
        ("AT6", not (
            better.vol_velocity >= a["at6_vv_min"]
            and better.leg.ltp_chg_pct > 0
            and sc["d11"] >= a["at6_d11_min"]
            and sc["d2"] >= a["at6_d2_min"]
        )),
        ("AT7", at7),
    ) if hit]
    if blocks:
        reasons.append(f"{tag} blocked by {'+'.join(blocks)}")
        return None
    reasons.append(
        f"{tag}: |spread|={spread:.2f} >= {hr['min_spread']} -> watching {better.side} for a "
        f"> Rs{hr['min_fall_rupees']} fall over {hr['lookback_s']}s"
    )
    return {
        "side": better.side, "adj": better.adj, "other_adj": other.adj, "spread": round(spread, 2),
        "min_fall_rupees": float(hr["min_fall_rupees"]), "lookback_s": float(hr["lookback_s"]),
    }


def decide(v: MarketView, market: dict[str, Any], gates: tuple[list[str], list[str], bool], sides: dict[str, SideResult], cfg: Cfg) -> dict[str, Any]:
    """Combine market features, gates and both sides into a verdict card."""
    fatal, dq_flags, ev_sit = gates
    regime = market["regime"]
    card: dict[str, Any] = {
        "ts": v.now.isoformat(),
        "index": v.index,
        "spot": v.spot,
        "vix": v.vix,
        "atm": v.atm,
        "expiry": v.expiry.isoformat() if v.expiry else None,
        "dte": v.dte,
        "regime": regime,
        "regime_locked": market["regime_locked"],
        "regime_shadow": market["regime_shadow"],
        "avg_iv_chg": round(market["avg_iv_chg"], 2),
        "vix_chg": round(market["vix_chg"], 2),
        "pcr": round(market["pcr"], 2),
        "max_pain": market["max_pain"],
        "dq_flags": dq_flags,
        "reasons": ["regime panic override re-eval"] if market["panic_override"] else [],
        "verdict": "SKIP",
        "live": False,
        "lots": 0,
        "sit_out": False,
        "sides": sides,
        "chosen": None,
        "tier": None,
        "at": {},
        "spread": None,
        "spread_rule_fired": False,
        "dominance_rule_fired": False,
        "dip_watch": None,
    }
    if fatal:
        card["reasons"] += fatal
        card["sit_out"] = ev_sit or regime == "C"
        card["gate"] = fatal[0]
        return _finish(card)
    if sides:
        card["spread"] = round(abs(sides["CE"].adj - sides["PE"].adj), 2)
    viable = {s: r for s, r in sides.items() if not r.vetoes}
    if not viable:
        better = max(sides.values(), key=lambda r: r.adj)
        other = sides["PE" if better.side == "CE" else "CE"]
        card["chosen"] = better.side
        card["reasons"] += [f"{r.side}:{k}" for r in (better, other) for k in r.vetoes]
        card["dip_watch"] = hard_skip_dip(better, other, regime, v, cfg, card["reasons"])
        card["sit_out"] = regime == "C"
        return _finish(card)
    if len(viable) == 2 and sides["CE"].adj == sides["PE"].adj:
        chosen = sides["CE"] if sides["CE"].move_pct >= 0 else sides["PE"]
    else:
        chosen = max(viable.values(), key=lambda r: r.adj)
    card["chosen"] = chosen.side
    sc = chosen.scores

    flags = context_flags(v, regime, chosen.move_pct, market["vix_chg"], market["broke_range"], sc["d3"], cfg)
    on = {k for k, x in flags.items() if x is True}
    card["flags"] = [*sorted(on), f"phase:{flags['phase']}"]
    prof = on | ({flags["phase"]} if flags["phase"] in cfg["weights"]["profiles"] else set())
    card["weighted_adj"], card["weight_profiles"] = shadow_weighted(sc, prof, chosen.discount, cfg)

    tier = tier_of(sc["d1"], sc["d2"], cfg)
    verdict, table_lots = decision_band(chosen.adj, tier, cfg)
    card["tier"] = tier
    card["verdict_pre_veto"] = verdict
    card["shadow_verdict"] = decision_band(card["weighted_adj"], tier, cfg)[0]
    if verdict == "ENTER" and regime == "C":
        verdict = "WATCH"
        card["reasons"].append("crush veto: ENTER->WATCH")
    a = cfg["antitrap"]
    at4 = sc["d1"] >= a["at4_d1_min"] and abs(chosen.dirmove) < a["at4_dirmove_pct"]
    if at4 and verdict == "ENTER":
        verdict = "WATCH"
        card["reasons"].append("AT4 wait_no_follow_through: ENTER->WATCH")

    risk = []
    if sc["d7"] <= -2:
        risk.append("d7_reduce_lot")
    if sc["d12"] == -1:
        risk.append("d12_expensive")
    risk += [f for f in ("vix_panic", "event_near", "thin_liquidity", "risk_off") if flags.get(f)]
    if "dq_pcr_conflict" in dq_flags:
        risk.append("dq_pcr_conflict")
    card["risk_flags"] = risk

    at2 = sc["d9"] < 1
    at3 = abs(chosen.move_pct) <= a["at3_move_pct"] and sc["d11"] == 0
    at6 = not (
        chosen.vol_velocity >= a["at6_vv_min"]
        and chosen.leg.ltp_chg_pct > 0
        and sc["d11"] >= a["at6_d11_min"]
        and sc["d2"] >= a["at6_d2_min"]
    )
    at7, at7_pct = premium_dislocation(v.leg_bars.get(chosen.side, ()), v.index_bars, chosen.leg.delta, cfg)
    card["at"] = {"AT1": chosen.at1, "AT2": at2, "AT3": at3, "AT4": at4, "AT6": at6, "AT7": at7}
    card["at7_dislocation_pct"] = at7_pct
    forced = chosen.at1 or at2 or at3 or at6 or at7
    for name, hit in (
        ("AT1 label_lied", chosen.at1),
        ("AT2 no_candle_confirm", at2),
        ("AT3 mean_reversion", at3),
        ("AT6 kinetic_fail", at6),
        ("AT7 premium_dislocation", at7),
    ):
        if hit:
            card["reasons"].append(f"{name}: LOG-ONLY")

    # Conviction gate
    c = cfg["conviction"]
    live_min = c["live_min"]
    if "d12_expensive" in risk:
        live_min = max(live_min, c["d12_expensive_min"])
    if len(risk) >= c["many_flags_n"]:
        live_min = max(live_min, c["many_flags_min"])
    lots = max(0, table_lots - 1) if "d7_reduce_lot" in risk else table_lots
    live = verdict == "ENTER" and tier == "T1" and chosen.adj >= live_min and lots > 0
    reason = ""
    if live:
        lots = min(lots, c["live_max_lots"])
    else:
        lots, reason = 0, ("LOG-ONLY (pre-Gate-1)" if verdict == "ENTER" else "")
    if live and forced:
        live, lots, reason = False, 0, "anti-trap forced LOG-ONLY"
    card["live_min"] = live_min

    # Side-divergence rule (operator, 2026-09-27, F-114)
    sr = cfg.get("spread_rule") or {}
    spread = abs(sides["CE"].adj - sides["PE"].adj)
    if sr.get("enabled") and spread >= float(sr["min_spread"]) and chosen.adj > float(sr["min_side_score"]):
        if forced or at4:
            card["reasons"].append(f"spread rule |adj_CE-adj_PE|={spread:.2f} blocked by anti-trap")
        else:
            card["spread_rule_fired"] = True
            verdict, live = "ENTER", True
            lots = min(max(lots, table_lots, int(sr["lots"])), c["live_max_lots"])
            reason = (
                f"spread rule: |adj_CE-adj_PE|={spread:.2f} >= {sr['min_spread']} and "
                f"{chosen.side} adj={chosen.adj} > {sr['min_side_score']} -> live ENTER"
            )

    # One-sided dominance rule (operator, 2026-10-14, F-121) -- an additional
    # trigger beside the spread rule: chosen adj > 12 and the other side < 2.
    dr = cfg.get("dominance_rule") or {}
    other = sides["PE" if chosen.side == "CE" else "CE"]
    if dr.get("enabled") and chosen.adj > float(dr["min_side_score"]) and other.adj < float(dr["max_other_score"]):
        if forced or at4:
            card["reasons"].append(
                f"dominance rule {chosen.side} adj={chosen.adj} / {other.side} adj={other.adj} blocked by anti-trap"
            )
        else:
            card["dominance_rule_fired"] = True
            verdict, live = "ENTER", True
            lots = min(max(lots, table_lots, int(dr["lots"])), c["live_max_lots"])
            dom_reason = (
                f"dominance rule: {chosen.side} adj={chosen.adj} > {dr['min_side_score']} and "
                f"{other.side} adj={other.adj} < {dr['max_other_score']} -> live ENTER"
            )
            reason = f"{reason}; {dom_reason}" if card["spread_rule_fired"] else dom_reason

    card["verdict"], card["live"], card["lots"] = verdict, live, lots
    if reason:
        card["reasons"].append(reason)
    if verdict in ("ENTER", "WATCH"):
        row = v.chain.get(v.atm, {})
        straddle = row["CE"].ltp + row["PE"].ltp if "CE" in row and "PE" in row else 0.0
        card["targets"] = native_targets(
            chosen.leg.ltp, straddle, chosen.leg.ltp_chg_pct, v,
            v.leg_bars.get(chosen.side, ()), sc["d11"], chosen.side, market["base"], cfg,
        )
        card["entry_ref"] = chosen.leg.ltp
    if verdict == "WATCH":
        base = market["base"]
        lvl = base["y_high"] if chosen.side == "CE" else base["y_low"]
        where = "beyond y_high" if chosen.side == "CE" else "beyond y_low"
        card["at5_trigger"] = f"5m close {where} ({lvl:.1f}) with vol_velocity >= {a['at5_vv_min']}"
    return _finish(card)


def _finish(card: dict[str, Any]) -> dict[str, Any]:
    card["decision"] = human_decision(card["verdict"], card["live"], card["sit_out"])
    return card


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def _no_atm_card(v: MarketView) -> dict[str, Any]:
    return _finish({
        "ts": v.now.isoformat(), "index": v.index, "spot": v.spot, "vix": v.vix, "atm": v.atm,
        "expiry": v.expiry.isoformat() if v.expiry else None, "dte": v.dte,
        "verdict": "SKIP", "live": False, "lots": 0, "sit_out": False, "sides": {},
        "chosen": None, "gate": "no_atm_chain", "reasons": ["No ATM chain (CE or PE leg missing)"],
        "at": {}, "dq_flags": [], "spread": None, "spread_rule_fired": False,
        "dominance_rule_fired": False, "dip_watch": None,
    })


def _has_atm(v: MarketView) -> bool:
    row = v.chain.get(v.atm, {})
    return "CE" in row and "PE" in row


def evaluate(v: MarketView, cfg: Cfg) -> dict[str, Any]:
    """Synchronous evaluation -- the reference path, used by the parity test."""
    if not _has_atm(v):
        return _no_atm_card(v)
    market = market_features(v, cfg)
    fatal_ev, near, ev_sit = event_gate(v, cfg)
    fatal_dq, dq_flags = data_quality(v, near, market["pcr"], cfg)
    fatal = fatal_ev + fatal_dq
    sides = {} if fatal else {s: score_side(s, v, market, cfg) for s in SIDES}
    return decide(v, market, (fatal, dq_flags, ev_sit), sides, cfg)


async def evaluate_async(v: MarketView, cfg: Cfg) -> dict[str, Any]:
    """Concurrent evaluation: market features and gates run side by side, then
    all 24 dimension calls (12 per side) are dispatched together, then the
    decision combines them. Same result as `evaluate`."""
    if not _has_atm(v):
        return _no_atm_card(v)
    run = asyncio.to_thread
    market, (fatal_ev, near, ev_sit) = await asyncio.gather(
        run(market_features, v, cfg), run(event_gate, v, cfg)
    )
    fatal_dq, dq_flags = await run(data_quality, v, near, market["pcr"], cfg)
    fatal = fatal_ev + fatal_dq
    sides: dict[str, SideResult] = {}
    if not fatal:
        ctxs = {s: side_context(s, v, market, cfg) for s in SIDES}
        jobs = [(s, k, fn) for s in SIDES for k, fn in DIMENSIONS.items()]

        async def one(s: str, fn: Callable[[dict[str, Any]], Dim]) -> Dim:
            return fn(ctxs[s])

        results = await asyncio.gather(*(one(s, fn) for s, _k, fn in jobs))
        per_side: dict[str, dict[str, Dim]] = {s: {} for s in SIDES}
        for (s, k, _fn), res in zip(jobs, results, strict=True):
            per_side[s][k] = res
        sides = {s: finish_side(ctxs[s], per_side[s], cfg) for s in SIDES}
    return decide(v, market, (fatal, dq_flags, ev_sit), sides, cfg)
