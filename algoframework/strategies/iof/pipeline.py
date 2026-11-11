"""run_signal(snapshot, cfg) -- PURE. Verbatim port of `iof_v2`'s
`iof/pipeline.py`. No I/O, no clock; time is `snapshot.taken_at`. Same snapshot
+ same config => identical card, forever.

Returns the `card` dict in the original build's shape; `strategy.py` maps it
onto the framework `Decision` and the signal CSV renders it.
"""

from __future__ import annotations

from typing import Any

from . import antitrap as AT
from . import clusters as CL
from . import context as CTX
from . import dimensions as D
from . import feat as F
from . import regime as RG
from . import targets as TG
from . import tiers as T
from . import weights as W
from .models import Snapshot


def _iv_chg(iv_now: float, base: float) -> float:
    if base <= 0:
        return 0.0
    return (iv_now - base) / base * 100.0


def _score_side(
    side: str, snap: Snapshot, pcr: float, regime: str, cfg: dict[str, Any]
) -> dict[str, Any]:
    row = snap.atm_row()
    assert row is not None
    q = row.ce if side == "CE" else row.pe
    assert q is not None
    base = snap.baselines.iv_base_ce if side == "CE" else snap.baselines.iv_base_pe
    ivc = _iv_chg(q.iv, base)
    move = F.spot_move_pct(snap.spot, snap.baselines.y_close)
    broke_h = snap.spot > snap.baselines.y_high > 0
    broke_l = snap.baselines.y_low > 0 and snap.spot < snap.baselines.y_low
    thr = cfg["indices"][snap.index]["d11_threshold_pct"]
    cands = snap.option_candles_5m.get((snap.atm_strike, side), ())
    vv = F.vol_velocity(cands)
    scores: dict[str, int] = {}
    notes: dict[str, str] = {}
    skips: list[str] = []

    def put(k: str, res: tuple[int, str | None, str]) -> None:
        s, skip, note = res
        scores[k], notes[k] = s, note
        if skip:
            skips.append(skip)

    put("d1", D.d1_iv_change(ivc, cfg))
    cand_strike = snap.candidate_strike or snap.atm_strike
    d2s, d2skip, d2note = D.d2_buildup(q, cand_strike, snap.atm_strike, snap.strike_step, cfg)
    d2s, at1 = AT.at1_label_lied(q, d2s)
    if at1:
        d2note += "+AT1cap"
    scores["d2"], notes["d2"] = d2s, d2note
    if d2skip:
        skips.append(d2skip)
    put("d3", D.d3_liquidity(q, cfg))
    put("d4", D.d4_pcr_agreement(side, pcr, cfg))
    put("d5", D.d5_ltp_change(q, cfg))
    put("d6", D.d6_delta_band(q, cfg))
    put("d7", D.d7_maxpain_pcr(side, snap, pcr, cfg))
    put("d8", D.d8_regime_time(regime, snap, cfg))
    put("d9", D.d9_own_candles(cands, vv, snap.dte, move, side, cfg))
    put("d10", D.d10_greeks(ivc, snap.dte, snap, snap.atm_strike, cfg))
    put("d11", D.d11_spot_momentum(side, move, broke_h, broke_l, thr, cfg))
    put("d12", D.d12_vrp(snap.vix, snap.baselines.hv30, cfg))
    raw = sum(scores.values())
    disc, disc_notes = CL.discount(scores, cfg)
    adj = raw + disc
    return {
        "side": side,
        "quote": q,
        "iv_chg": round(ivc, 2),
        "scores": scores,
        "notes": notes,
        "hard_skips": skips,
        "raw": raw,
        "cluster_disc": disc,
        "cluster_notes": disc_notes,
        "adj": adj,
        "at1_fired": at1,
        "vol_velocity": round(vv, 2),
        "move_pct": round(move, 3),
        "dirmove": round(move if side == "CE" else -move, 3),
        "broke_high": broke_h,
        "broke_low": broke_l,
    }


def run_signal(snap: Snapshot, cfg: dict[str, Any]) -> dict[str, Any]:
    b = snap.baselines
    card: dict[str, Any] = {
        "index": snap.index,
        "taken_at": snap.taken_at.isoformat(),
        "stamp": cfg.get("_stamp", ""),
        "verdict": "SKIP",
        "live": False,
        "lots": 0,
        "sit_out": False,
        "reasons": [],
        "flags": {},
        "both_sides": {},
        "dip_watch": None,
        "atm_strike": snap.atm_strike,
        "expiry": snap.expiry,
        "dte": snap.dte,
        "spot": snap.spot,
        "timeframe": cfg["data"]["candle_tf_min"],
        "timeframe_source": "fixed",
        "market_mode": snap.market_mode,
    }
    row = snap.atm_row()
    avg_iv_chg = 0.0
    if row and row.ce and row.pe:
        avg_iv_chg = (_iv_chg(row.ce.iv, b.iv_base_ce) + _iv_chg(row.pe.iv, b.iv_base_pe)) / 2.0
    vchg = RG.vix_chg_pct(snap.vix, b.vix_prev)
    broke = (snap.spot > b.y_high > 0) or (b.y_low > 0 and snap.spot < b.y_low)
    regime = (
        b.regime if b.regime_locked else RG.classify(avg_iv_chg, snap.vix, b.vix_prev, broke, cfg)
    )
    card["regime_shadow_intraday"] = RG.classify(avg_iv_chg, snap.vix, b.vix_prev, broke, cfg)
    if b.regime_locked and snap.vix > cfg["regime"]["panic_override_vix"]:
        regime = RG.classify(avg_iv_chg, snap.vix, b.vix_prev, broke, cfg)
        card["reasons"].append("regime panic override re-eval")
    card["regime"] = regime
    card["avg_atm_iv_chg"] = round(avg_iv_chg, 2)
    card["vix_chg"] = round(vchg, 2)

    ev_fatal, event_near, ev_sit = _event_gate(snap, cfg)
    dq_fatal, dq_flags = _dq_check(snap, event_near, cfg)
    card["dq_flags"] = dq_flags
    if ev_fatal or dq_fatal:
        card["reasons"] += ev_fatal + dq_fatal
        card["sit_out"] = ev_sit or regime == "C"
        card["verdict"] = "SKIP"
        return card

    pcr = F.pcr(snap.chain)
    card["pcr"] = round(pcr, 2)
    sides = {s: _score_side(s, snap, pcr, regime, cfg) for s in ("CE", "PE")}
    for s, r in sides.items():
        card["both_sides"][s] = (
            r["adj"] if not r["hard_skips"] else "HARD_SKIP:" + ",".join(r["hard_skips"])
        )
    viable = {s: r for s, r in sides.items() if not r["hard_skips"]}
    if not viable:
        better = max(sides.values(), key=lambda r: r["adj"])
        card["chosen"] = better
        card["reasons"] += [f"{better['side']}:{k}" for k in better["hard_skips"]]
        other = sides["PE" if better["side"] == "CE" else "CE"]
        card["reasons"] += [f"{other['side']}:{k}" for k in other["hard_skips"]]
        card["sides_detail"] = sides
        # Recorded for the both-sides log even though the spread rule cannot
        # fire here: a hard skip means the leg is untradeable.
        card["side_spread"] = round(abs(sides["CE"]["adj"] - sides["PE"]["adj"]), 2)
        card["spread_rule_fired"] = False
        card["dominance_rule_fired"] = False
        card["dip_watch"] = _hard_skip_dip(better, other, regime, snap, cfg, card["reasons"])
        card["sit_out"] = regime == "C"
        card["verdict"] = "SKIP"
        return card
    if len(viable) == 2 and abs(sides["CE"]["adj"] - sides["PE"]["adj"]) < 1e-9:
        chosen = sides["CE"] if sides["CE"]["move_pct"] >= 0 else sides["PE"]
    else:
        chosen = max(viable.values(), key=lambda r: r["adj"])
    card["chosen"] = chosen
    card["sides_detail"] = sides

    thr = cfg["indices"][snap.index]["d11_threshold_pct"]
    fl = CTX.flags(snap, regime, chosen["move_pct"], vchg, broke, thr, chosen["scores"]["d3"], cfg)
    fl_set = {k for k, v in fl.items() if v is True}
    card["flags"] = [*sorted(fl_set), f"phase:{fl['phase']}"]
    profile_flags = fl_set | ({fl["phase"]} if fl["phase"] in cfg["weights"]["profiles"] else set())
    wa, _wmap, fired_profiles = W.weighted_adj(
        chosen["scores"], profile_flags, chosen["cluster_disc"], cfg
    )
    card["weighted_adj"] = wa
    card["weight_profiles_fired"] = fired_profiles

    tr = T.tier(chosen["scores"]["d1"], chosen["scores"]["d2"], cfg)
    verdict, table_lots = T.decide(chosen["adj"], tr, cfg)
    card["tier"] = tr
    card["verdict_pre_veto"] = verdict
    card["shadow_verdict"] = T.decide(wa, tr, cfg)[0]
    if verdict == "ENTER" and regime == "C":
        verdict = "WATCH"
        card["reasons"].append("crush veto: ENTER->WATCH")
    at4 = AT.at4_wait_no_follow_through(chosen["scores"]["d1"], chosen["dirmove"], cfg)
    if at4 and verdict == "ENTER":
        verdict = "WATCH"
        card["reasons"].append("AT4 wait_no_follow_through: ENTER->WATCH")
    card["at4"] = at4

    rf = T.collect_risk_flags(chosen["scores"], fl, dq_flags, chosen["notes"])
    card["risk_flags"] = rf
    at2 = AT.at2_no_candle_confirm(chosen["scores"]["d9"])
    at3 = AT.at3_mean_reversion(chosen["move_pct"], chosen["scores"]["d11"], cfg)
    at6 = AT.at6_kinetic_fail(
        chosen["vol_velocity"],
        chosen["quote"].ltp_change_pct,
        chosen["scores"]["d11"],
        chosen["scores"]["d2"],
        cfg,
    )
    at7_fired, at7_val = AT.at7_premium_dislocation(
        snap.option_candles_5m.get((snap.atm_strike, chosen["side"]), ()),
        snap.index_candles_5m,
        chosen["quote"].delta,
        cfg,
    )
    card["at"] = {
        "at1": chosen["at1_fired"],
        "at2": at2,
        "at3": at3,
        "at4": at4,
        "at6": at6,
        "at7": at7_fired,
        "at7_dislocation_pct": at7_val,
    }
    forced = chosen["at1_fired"] or at2 or at3 or at6 or at7_fired
    for name, hit in (
        ("AT1 label_lied", chosen["at1_fired"]),
        ("AT2 no_candle_confirm", at2),
        ("AT3 mean_reversion", at3),
        ("AT6 kinetic_fail", at6),
        ("AT7 premium_dislocation", at7_fired),
    ):
        if hit:
            card["reasons"].append(f"{name}: LOG-ONLY")
    conv = T.conviction_gate(verdict, tr, chosen["adj"], table_lots, rf, forced, cfg)

    # -- OPERATOR RULE, 2026-09-27: side-divergence override ------------------
    # NOT from iof_v2. `|adj_CE - adj_PE| >= spread_rule.min_spread` AND the
    # chosen side's `adj > spread_rule.min_side_score` promotes the chosen side
    # to a LIVE ENTER regardless of tier (T3 included) and of the decision band,
    # bypassing the conviction gate. Two close sides, or a wide spread between
    # two weak sides, is a no-go (operator revision of 2026-09-27, F-114).
    #
    # Anti-traps still restrict -- STRATEGY.md Step 12: "these can only restrict,
    # never promote" -- so AT1/2/3/6/7 (`forced`) and AT4 block the promotion.
    # It is also not applied when either side hard-skipped: `run_signal` has
    # already returned SKIP above in that case, because a hard skip says the leg
    # is untradeable and a score spread cannot undo that.
    spread = abs(sides["CE"]["adj"] - sides["PE"]["adj"])
    card["side_spread"] = round(spread, 2)
    card["spread_rule_fired"] = False
    sr = cfg.get("spread_rule") or {}
    if (
        bool(sr.get("enabled"))
        and spread >= float(sr["min_spread"])
        and chosen["adj"] > float(sr["min_side_score"])
    ):
        if forced or at4:
            card["reasons"].append(f"spread rule |adj_CE-adj_PE|={spread:.2f} blocked by anti-trap")
        else:
            card["spread_rule_fired"] = True
            verdict = "ENTER"
            conv = {
                **conv,
                "live": True,
                "lots": min(
                    max(conv["lots"], table_lots, int(sr["lots"])),
                    cfg["conviction"]["live_max_lots"],
                ),
                "reason": (
                    f"spread rule: |adj_CE-adj_PE|={spread:.2f} >= {sr['min_spread']} and "
                    f"{chosen['side']} adj={chosen['adj']} > {sr['min_side_score']} -> live ENTER"
                ),
            }

    # -- OPERATOR RULE, 2026-10-14: one-sided dominance -----------------------
    # NOT from iof_v2. An additional trigger beside the spread rule (either one
    # promotes): the chosen side's `adj > dominance_rule.min_side_score` (12) AND
    # the other side's `adj < dominance_rule.max_other_score` (2) is a live ENTER
    # on the chosen side -- BUY CALL when CE dominates, BUY PUT when PE does.
    # Same boundaries as F-114: anti-traps veto it, a hard-skipped leg is never
    # rescued (returned above), and the "dominant" side must be the chosen one --
    # a hard-skipped side scoring above 12 does not qualify the trade (F-121).
    other = sides["PE" if chosen["side"] == "CE" else "CE"]
    card["dominance_rule_fired"] = False
    dr = cfg.get("dominance_rule") or {}
    if (
        bool(dr.get("enabled"))
        and chosen["adj"] > float(dr["min_side_score"])
        and other["adj"] < float(dr["max_other_score"])
    ):
        if forced or at4:
            card["reasons"].append(
                f"dominance rule {chosen['side']} adj={chosen['adj']} / "
                f"{other['side']} adj={other['adj']} blocked by anti-trap"
            )
        else:
            card["dominance_rule_fired"] = True
            verdict = "ENTER"
            dom_reason = (
                f"dominance rule: {chosen['side']} adj={chosen['adj']} > {dr['min_side_score']} "
                f"and {other['side']} adj={other['adj']} < {dr['max_other_score']} -> live ENTER"
            )
            conv = {
                **conv,
                "live": True,
                "lots": min(
                    max(conv["lots"], table_lots, int(dr["lots"])),
                    cfg["conviction"]["live_max_lots"],
                ),
                "reason": (
                    f"{conv['reason']}; {dom_reason}" if card["spread_rule_fired"] else dom_reason
                ),
            }

    card["verdict"] = verdict
    card["live"] = conv["live"]
    card["lots"] = conv["lots"]
    card["conviction"] = conv
    if conv["reason"]:
        card["reasons"].append(conv["reason"])
    if verdict in ("ENTER", "WATCH"):
        q = chosen["quote"]
        straddle = 0.0
        if row and row.ce and row.pe:
            straddle = row.ce.ltp + row.pe.ltp
        card["targets"] = TG.compute(
            q.ltp,
            straddle,
            q.ltp_change_pct,
            snap.taken_at.time(),
            snap.option_candles_5m.get((snap.atm_strike, chosen["side"]), ()),
            snap.dte,
            cfg["indices"][snap.index]["lot_size"],
            chosen["scores"]["d11"],
            snap.spot,
            b.y_high,
            b.y_low,
            chosen["side"],
            cfg,
        )
        card["entry_ref"] = q.ltp
    if verdict == "WATCH":
        card["at5_trigger"] = AT.at5_trigger(chosen["side"], b.y_high, b.y_low, cfg)
    return card


def _hard_skip_dip(
    better: dict[str, Any],
    other: dict[str, Any],
    regime: str,
    snap: Snapshot,
    cfg: dict[str, Any],
    reasons: list[str],
) -> dict[str, Any] | None:
    """OPERATOR RULE, 2026-10-23: hard-skip override with a 5m dip entry (F-123).

    NOT from iof_v2. Reached only when BOTH sides hard-skipped. The higher-adj
    side arms a dip watch when its adj > min_side_score, the spread is >=
    min_spread, none of its hard skips is in never_override (d3_illiquid: no
    fair fill), and no anti-trap, AT4 or regime C blocks it. The watch is the
    scan's half of the rule; the tick half (LTP fell > min_fall_rupees over
    lookback_s on the traded strike) lives in the paper books, not here --
    this function stays pure. The card's verdict is not changed.
    """
    hr = cfg.get("hard_skip_dip_rule") or {}
    if not hr.get("enabled"):
        return None
    spread = abs(better["adj"] - other["adj"])
    if spread < float(hr["min_spread"]) or better["adj"] <= float(hr["min_side_score"]):
        return None
    side = better["side"]
    tag = f"dip rule {side} adj={better['adj']} / {other['side']} adj={other['adj']}"
    banned = sorted(set(better["hard_skips"]) & set(hr["never_override"]))
    if banned:
        reasons.append(f"{tag} not armed: {','.join(banned)} is never overridden")
        return None
    sc = better["scores"]
    at7, _ = AT.at7_premium_dislocation(
        snap.option_candles_5m.get((snap.atm_strike, side), ()),
        snap.index_candles_5m,
        better["quote"].delta,
        cfg,
    )
    blocks = [
        name
        for name, hit in (
            ("regime C", regime == "C"),
            ("AT1", better["at1_fired"]),
            ("AT2", AT.at2_no_candle_confirm(sc["d9"])),
            ("AT3", AT.at3_mean_reversion(better["move_pct"], sc["d11"], cfg)),
            ("AT4", AT.at4_wait_no_follow_through(sc["d1"], better["dirmove"], cfg)),
            (
                "AT6",
                AT.at6_kinetic_fail(
                    better["vol_velocity"], better["quote"].ltp_change_pct, sc["d11"], sc["d2"], cfg
                ),
            ),
            ("AT7", at7),
        )
        if hit
    ]
    if blocks:
        reasons.append(f"{tag} blocked by {'+'.join(blocks)}")
        return None
    reasons.append(
        f"{tag}: |spread|={spread:.2f} >= {hr['min_spread']} -> watching {side} for a "
        f"> Rs{hr['min_fall_rupees']} fall over {hr['lookback_s']}s"
    )
    return {
        "side": side,
        "adj": better["adj"],
        "other_adj": other["adj"],
        "spread": round(spread, 2),
        "min_fall_rupees": float(hr["min_fall_rupees"]),
        "lookback_s": float(hr["lookback_s"]),
    }


# -- gates (port of iof/engine/gates.py, minus the wall-clock market gate which
#    the framework's Session already owns) ------------------------------------


def _dq_check(snap: Snapshot, event_near: bool, cfg: dict[str, Any]) -> tuple[list[str], list[str]]:
    dq = cfg["dq"]
    fatal: list[str] = []
    flags: list[str] = []
    row = snap.atm_row()
    if row is None or row.ce is None or row.pe is None:
        if row is None or row.ce is None:
            fatal.append("dq_missing_atm_ce")
        if row is None or row.pe is None:
            fatal.append("dq_missing_atm_pe")
        return fatal, flags
    for side, q in (("ce", row.ce), ("pe", row.pe)):
        if q.iv > dq["iv_anomaly_pct"] and not event_near:
            fatal.append(f"dq_iv_anomaly_{side}")
        if not (dq["price_lo"] <= q.ltp <= dq["price_hi"]):
            fatal.append(f"dq_price_bounds_{side}")
    n = dq["wrong_expiry_steps"]
    ks = {snap.atm_strike + i * snap.strike_step for i in range(-n, n + 1)}
    tot = 0.0
    for r in snap.chain:
        if r.strike in ks:
            if r.ce is not None:
                tot += r.ce.oi
            if r.pe is not None:
                tot += r.pe.oi
    if tot <= 0:
        fatal.append("dq_wrong_expiry")
    if (row.ce.ltp + row.pe.ltp) < dq["straddle_parity_pct_of_spot"] / 100.0 * snap.spot:
        fatal.append("dq_straddle_parity")
    if F.pcr(snap.chain) > dq["pcr_conflict"]:
        flags.append("dq_pcr_conflict")
    return fatal, flags


def _event_gate(snap: Snapshot, cfg: dict[str, Any]) -> tuple[list[str], bool, bool]:
    fatal: list[str] = []
    near = False
    sit_out = False
    win = cfg["events"]["timed_block_min"]
    for ev in snap.events:
        if ev.get("scope") == "budget":
            fatal.append("budget_day: engine vetoes option buying")
            sit_out = True
        ma = ev.get("minutes_ahead")
        if ma is not None and 0 <= ma <= win:
            fatal.append(f"event_within_{win}min: {ev.get('name', '?')}")
        near = True
    return fatal, near, sit_out
