"""D1-D12 -- verbatim port of `iof_v2`'s `iof/engine/dimensions.py`.

Each returns ``(score, hard_skip_or_None, note)``. Scores are SIGNED (a
dimension can be negative); ``raw = sum(scores)`` and ``adj = raw +
cluster_disc`` (the discount is negative). Every number comes from ``cfg``.
"""

from __future__ import annotations

from datetime import time as _time
from typing import Any

from . import feat as F
from .models import Candle, OptionQuote, Snapshot

Res = tuple[int, str | None, str]


def _tp(s: str) -> _time:
    h, m = s.split(":")
    return _time(int(h), int(m))


def d1_iv_change(iv_chg_pct: float, cfg: dict[str, Any]) -> Res:
    b = cfg["dims"]["d1"]
    x = iv_chg_pct
    if x > b["b5"]:
        return 5, None, f"iv_chg {x:+.1f}%"
    if x >= b["b4"]:
        return 4, None, f"iv_chg {x:+.1f}%"
    if x >= b["b3"]:
        return 3, None, f"iv_chg {x:+.1f}%"
    if x >= b["b2"]:
        return 2, None, f"iv_chg {x:+.1f}%"
    if x >= b["b1"]:
        return 1, None, f"iv_chg {x:+.1f}%"
    return 0, "d1_iv_crush", f"iv_chg {x:+.1f}% crush"


def d2_buildup(q: OptionQuote, strike: float, atm: float, step: float, cfg: dict[str, Any]) -> Res:
    b = cfg["dims"]["d2"]
    guard = cfg["oi_guard"]
    dltp, doi = q.ltp_change_pct, q.oi_change_pct(guard)
    steps_away = (abs(strike - atm) / step) if step > 0 else abs(strike - atm)
    if dltp >= 0 and doi >= 0:
        if steps_away <= b["near_steps"] and dltp > 0:
            s, note = 4, "LONG_BUILDUP(near)"
        elif steps_away <= b["mid_steps"]:
            s, note = 3, "LONG_BUILDUP(mid)"
        else:
            s, note = 2, "LONG_BUILDUP(far)"
    elif dltp >= 0 and doi < 0:
        s, note = 3, "SHORT_COVERING(capped)"
    elif dltp < 0 and doi >= 0:
        s, note = 0, "SHORT_BUILDUP"
    else:
        return -1, "d2_long_unwinding", "LONG_UNWINDING"
    if q.ask_bid_ratio > b["dom_cap_ratio"]:
        s = min(s, b["dom_cap_score"])
        note += "+DOM_cap"
    return s, None, note


def d3_liquidity(q: OptionQuote, cfg: dict[str, Any]) -> Res:
    b = cfg["dims"]["d3"]
    oi, vol = q.oi, q.volume
    if oi >= b["t3"]["oi"] and vol >= b["t3"]["vol"]:
        return 3, None, "deep"
    if oi >= b["t2"]["oi"] and vol >= b["t2"]["vol"]:
        return 2, None, "good"
    if oi >= b["t1"]["oi"] and vol >= b["t1"]["vol"]:
        return 1, None, "ok"
    if oi >= b["stale"]["oi"] and vol < b["stale"]["vol_below"]:
        return -1, "d3_stale_oi", "stale OI, no volume"
    return 0, "d3_illiquid", "illiquid"


def d4_pcr_agreement(side: str, pcr: float, cfg: dict[str, Any]) -> Res:
    del cfg
    if side == "CE":
        return int(pcr < 1.0), None, f"pcr {pcr:.2f}"
    return int(pcr > 1.0), None, f"pcr {pcr:.2f}"


def d5_ltp_change(q: OptionQuote, cfg: dict[str, Any]) -> Res:
    b = cfg["dims"]["d5"]
    x = q.ltp_change_pct
    if x > b["b3"]:
        if q.volume >= b["thin_vol"]:
            return 3, None, f"ltp {x:+.1f}%"
        return b["thin_cap"], None, f"ltp {x:+.1f}% (thin vol)"
    if x >= b["b2"]:
        return 2, None, f"ltp {x:+.1f}%"
    if x >= b["b1"]:
        return 1, None, f"ltp {x:+.1f}%"
    return 0, None, f"ltp {x:+.1f}%"


def d6_delta_band(q: OptionQuote, cfg: dict[str, Any]) -> Res:
    b = cfg["dims"]["d6"]
    d = abs(q.delta)
    if b["full_lo"] <= d <= b["full_hi"]:
        return 2, None, f"|delta| {d:.2f}"
    if b["half_lo"] <= d <= b["half_hi"]:
        return 1, None, f"|delta| {d:.2f}"
    return 0, None, f"|delta| {d:.2f}"


def d7_maxpain_pcr(side: str, snap: Snapshot, pcr: float, cfg: dict[str, Any]) -> Res:
    b = cfg["dims"]["d7"]
    t = snap.taken_at.time()
    if t < _tp(b["switch_time"]):
        g = b["guard"]
        live_ce = sum(1 for r in snap.chain if r.ce and r.ce.oi > 0)
        live_pe = sum(1 for r in snap.chain if r.pe and r.pe.oi > 0)
        if live_ce < g["min_live_strikes_per_side"] or live_pe < g["min_live_strikes_per_side"]:
            return 0, None, "max_pain unavailable (thin chain guard)"
        mp = F.max_pain(snap.chain)
        if snap.spot <= 0 or mp <= 0:
            return 0, None, "max_pain unavailable"
        conc = F.oi_concentration(snap.chain, mp, "CE" if side == "CE" else "PE", snap.strike_step)
        if conc > g["conc_cap"]:
            return 0, None, f"max_pain unreliable (conc {conc:.1f})"
        diff = (mp - snap.spot) / snap.spot * 100.0
        if side == "PE":
            diff = -diff
        if diff < 0:
            return -3, None, f"mp diff {diff:+.2f}% wrong side"
        if diff <= b["prenoon"]["b3"]:
            return 3, None, f"mp diff {diff:+.2f}%"
        if diff <= b["prenoon"]["b1"]:
            return 1, None, f"mp diff {diff:+.2f}%"
        if diff <= b["prenoon"]["bm1"]:
            return -1, None, f"mp diff {diff:+.2f}%"
        return -3, None, f"mp diff {diff:+.2f}% far"
    bands = b["ce_pcr"] if side == "CE" else b["pe_pcr"]
    if side == "CE":
        for k, s in (("b3", 3), ("b2", 2), ("b1", 1), ("b0", 0)):
            if pcr >= bands[k]:
                return s, None, f"pcr {pcr:.2f}"
        return -1, None, f"pcr {pcr:.2f}"
    for k, s in (("b3", 3), ("b2", 2), ("b1", 1), ("b0", 0)):
        if pcr <= bands[k]:
            return s, None, f"pcr {pcr:.2f}"
    return -1, None, f"pcr {pcr:.2f}"


def d8_regime_time(regime: str, snap: Snapshot, cfg: dict[str, Any]) -> Res:
    b = cfg["dims"]["d8"]
    t = snap.taken_at.time()
    if t >= _tp(b["late_override_time"]):
        return -1, None, "late session override"
    if regime == "C":
        s = b["c_noon"] if t >= _tp(b["c_noon_time"]) else b["c_base"]
        return s, None, "regime C"
    if regime == "A":
        return b["a_score"], None, "regime A"
    if t < _tp(b["b_t1"]):
        return b["b_s1"], None, "regime B early"
    if t < _tp(b["b_t2"]):
        return b["b_s2"], None, "regime B mid"
    if t < _tp(b["b_t3"]):
        return b["b_s3"], None, "regime B late-morning"
    return b["b_s0"], None, "regime B afternoon"


def _classify_candle(c: Candle, body_neutral: float) -> str:
    if c.body_ratio < body_neutral:
        return "N"
    return "G" if c.green else ("R" if c.red else "N")


def d9_own_candles(
    candles: tuple[Candle, ...],
    vol_velocity: float,
    dte: int,
    spot_move: float,
    side: str,
    cfg: dict[str, Any],
) -> Res:
    b = cfg["dims"]["d9"]
    cl = F.closed(candles)
    if len(cl) < 2:
        mv = spot_move if side == "CE" else -spot_move
        if mv > b["proxy_move"]:
            return 1, None, "no candles: spot proxy +"
        if mv < -b["proxy_move"]:
            return -1, None, "no candles: spot proxy -"
        return 0, None, "no candles: spot proxy 0"
    a, z = cl[-2], cl[-1]
    pair = _classify_candle(a, b["body_neutral"]) + _classify_candle(z, b["body_neutral"])
    if pair == "GG":
        s = 2 if z.volume > a.volume else 1
        note = f"{pair} vol{'+' if z.volume > a.volume else '='}"
    elif pair in ("NG", "GN"):
        s, note = 1, pair
    elif pair == "RG":
        s, note = 0, pair
    elif pair == "RR":
        return -2, "d9_bearish_candles", "RR"
    elif pair.endswith("R"):
        s, note = -1, pair
    else:
        s, note = 0, pair + " mixed"
    pre = cl[-(2 + b["retrace_lookback"]) : -2]
    if len(pre) == b["retrace_lookback"] and all(c.red for c in pre):
        s -= 1
        note += "+retrace"
    if vol_velocity < b["vv_cap_below"]:
        s = min(s, b["vv_cap_score"])
    if dte <= b["dte_cap"]:
        s = min(s, b["dte_cap_score"])
    s = max(b["clamp_lo"], min(b["clamp_hi"], s))
    return s, None, note


def d10_greeks(iv_chg: float, dte: int, snap: Snapshot, strike: float, cfg: dict[str, Any]) -> Res:
    b = cfg["dims"]["d10"]
    t = snap.taken_at.time()
    vega = 1 if iv_chg >= b["vega_ok"] else (0 if iv_chg >= b["vega_bad"] else -1)
    if dte <= b["theta_dte_bad"] or t >= _tp(b["theta_late"]):
        theta = -1
    elif dte >= b["theta_dte_good"] and t < _tp(b["theta_good_before"]):
        theta = 1
    else:
        theta = 0
    dist = abs(strike - snap.atm_strike) / snap.spot * 100.0 if snap.spot > 0 else 99.0
    gamma = 1 if dist <= b["gamma_near_pct"] else (0 if dist <= b["gamma_mid_pct"] else -1)
    s = vega + theta + gamma
    note = f"v{vega:+d} t{theta:+d} g{gamma:+d}"
    if vega == -1 and theta == -1:
        return s, "d10_greeks_hostile", note + " hostile"
    return s, None, note


def d11_spot_momentum(
    side: str,
    move_pct: float,
    broke_high: bool,
    broke_low: bool,
    threshold: float,
    cfg: dict[str, Any],
) -> Res:
    del cfg
    dirmove = move_pct if side == "CE" else -move_pct
    broke = broke_high if side == "CE" else broke_low
    if broke and dirmove >= threshold:
        return 2, None, f"breakout {dirmove:+.2f}%"
    if dirmove >= 0.1:
        return 1, None, f"with-trend {dirmove:+.2f}%"
    if dirmove <= -threshold:
        return -2, None, f"strong against {dirmove:+.2f}%"
    if dirmove <= -0.1:
        return -1, None, f"against {dirmove:+.2f}%"
    return 0, None, f"flat {dirmove:+.2f}%"


def d12_vrp(vix: float, hv30: float, cfg: dict[str, Any]) -> Res:
    b = cfg["dims"]["d12"]
    if hv30 <= 0 or vix <= 0:
        return 0, None, "vrp unavailable -> neutral"
    vrp = vix - hv30
    if vrp <= b["b2"]:
        return 2, None, f"vrp {vrp:+.1f}"
    if vrp <= b["b1"]:
        return 1, None, f"vrp {vrp:+.1f}"
    if vrp <= b["b0"]:
        return 0, None, f"vrp {vrp:+.1f}"
    return -1, None, f"vrp {vrp:+.1f} expensive"
