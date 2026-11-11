"""IOF v2 -- parity with the working `iof_v2` build.

The engine here is a port of that build's `iof/*`; the params are its
`iof/config/params.yaml` (now in `config/framework.yaml`). The `expansion`
snapshot is its `iof/mocks.py::expansion`, whose documented result is
D = 5,4,3,1,3,2,3,3,2,3,2,1 -> raw 32, clusters -4 -> adj 28, T1 ENTER, 2 lots.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import pytest
import yaml

from algoframework.core.contracts import (
    Candle as FwCandle,
)
from algoframework.core.contracts import (
    MarketMode,
    Snapshot,
    SourceCapabilities,
    Verdict,
)
from algoframework.core.modes import Mode
from algoframework.features.base import FeatureFrame
from algoframework.strategies.base import SessionContext
from algoframework.strategies.iof import models as M
from algoframework.strategies.iof.params import IofParamsIncomplete, require_iof_config
from algoframework.strategies.iof.pipeline import run_signal
from algoframework.strategies.iof.strategy import IofStrategy

ROOT = Path(__file__).resolve().parents[2]
_CFG_RAW = yaml.safe_load((ROOT / "config/framework.yaml").read_text())["strategy_params"]["iof"]


def cfg() -> dict[str, Any]:
    return require_iof_config(_CFG_RAW, underlying="NIFTY", stamp="teststamp")


# -- the expansion snapshot (port of iof_v2 mocks.expansion) ------------


def _candles(t0: datetime, seq: list[tuple[float, float, float]]) -> tuple[M.Candle, ...]:
    return tuple(
        M.Candle(
            o=o,
            h=max(o, c) + 1.0,
            low=min(o, c) - 1.0,
            c=c,
            volume=v,
            ts=t0 + timedelta(minutes=5 * i),
        )
        for i, (o, c, v) in enumerate(seq)
    )


def _index_candles_matching(
    t0: datetime, opt: tuple[M.Candle, ...], spot0: float, delta: float
) -> tuple[M.Candle, ...]:
    out, s = [], spot0
    for oc in opt:
        dc = 0.0
        if delta:
            dc = (oc.c - oc.o) / delta
        out.append(
            M.Candle(o=s, h=s + abs(dc) + 2, low=s - abs(dc) - 2, c=s + dc, volume=100000, ts=oc.ts)
        )
        s += dc
    return tuple(out)


def _chain(
    atm: float,
    step: float,
    ce_kw: dict[str, Any],
    pe_kw: dict[str, Any],
    mass_strike: float,
    n: int = 6,
) -> tuple[M.ChainRow, ...]:
    rows = []
    for i in range(-n, n + 1):
        k = atm + i * step
        ce: dict[str, Any] = dict(
            ltp=max(5.0, 100 - i * 12),
            prev_close=max(5.0, 98 - i * 12),
            oi=900000,
            oi_prev=900000 * 0.97,
            bid=1,
            ask=1.1,
            bid_qty=1000,
            ask_qty=1200,
            volume=600000,
            iv=14.0,
            delta=0.5 - i * 0.07,
        )
        pe: dict[str, Any] = dict(
            ltp=max(5.0, 100 + i * 12),
            prev_close=max(5.0, 98 + i * 12),
            oi=700000,
            oi_prev=700000 * 0.97,
            bid=1,
            ask=1.1,
            bid_qty=1000,
            ask_qty=1200,
            volume=600000,
            iv=14.0,
            delta=-(0.5 + i * 0.07),
        )
        if k == mass_strike:
            ce["oi"], pe["oi"] = 3000000, 3600000
            ce["oi_prev"], pe["oi_prev"] = 3000000 * 0.98, 3600000 * 0.98
        if i == 0:
            ce.update(ce_kw)
            pe.update(pe_kw)
        rows.append(M.ChainRow(strike=k, ce=M.OptionQuote(**ce), pe=M.OptionQuote(**pe)))
    return tuple(rows)


def expansion_snapshot() -> M.Snapshot:
    now = datetime(2026, 8, 14, 10, 15)
    atm, step, spot = 24300.0, 50.0, 24330.0
    y_close, y_high, y_low = 24185.0, 24310.0, 24080.0
    ce: dict[str, Any] = dict(
        ltp=110.5,
        prev_close=100.0,
        oi=1200000,
        oi_prev=1140000,
        bid=110.0,
        ask=111.0,
        bid_qty=1500,
        ask_qty=1800,
        volume=5500000,
        iv=15.9,
        delta=0.45,
    )
    pe: dict[str, Any] = dict(
        ltp=62.0,
        prev_close=70.0,
        oi=1000000,
        oi_prev=1050000,
        bid=61.5,
        ask=62.5,
        bid_qty=1500,
        ask_qty=1500,
        volume=2500000,
        iv=14.9,
        delta=-0.35,
    )
    chain = _chain(atm, step, ce, pe, mass_strike=24350.0)
    t0 = now - timedelta(minutes=35)
    oc = _candles(
        t0,
        [
            (96, 97, 90000),
            (97, 98, 95000),
            (98, 100, 100000),
            (100, 101, 105000),
            (101, 103, 110000),
            (103, 106, 240000),
            (106, 110.5, 60000),
        ],
    )
    idx = _index_candles_matching(t0, oc, spot - 20, 0.45)
    b = M.Baselines(
        iv_base_ce=15.0,
        iv_base_pe=14.8,
        vix_base=17.0,
        vix_prev=16.0,
        hv30=16.0,
        y_high=y_high,
        y_low=y_low,
        y_close=y_close,
        regime="A",
        regime_locked=True,
    )
    return M.Snapshot(
        index="NIFTY",
        taken_at=now,
        spot=spot,
        chain=chain,
        atm_strike=atm,
        strike_step=step,
        dte=7,
        vix=17.0,
        baselines=b,
        option_candles_5m={(atm, "CE"): oc, (atm, "PE"): oc[:2]},
        index_candles_5m=idx,
    )


# -- parity --------------------------------------------------------------


def test_expansion_reproduces_the_reference_card() -> None:
    card = run_signal(expansion_snapshot(), cfg())
    ce = card["sides_detail"]["CE"]
    assert [ce["scores"][f"d{i}"] for i in range(1, 13)] == [5, 4, 3, 1, 3, 2, 3, 3, 2, 3, 2, 1]
    assert ce["raw"] == 32
    assert ce["cluster_disc"] == -4  # vol n=3 (-2) + flow all-max (-1) + momentum all-max (-1)
    assert ce["adj"] == 28
    assert card["chosen"]["side"] == "CE"
    assert card["tier"] == "T1"
    assert card["verdict"] == "ENTER"
    assert card["live"] is True
    assert card["lots"] == 2


def test_scores_are_signed_not_clamped() -> None:
    """PE side of the expansion snapshot scores several negatives -- the port
    must sum them, not floor at zero."""
    pe = run_signal(expansion_snapshot(), cfg())["sides_detail"]["PE"]
    assert any(v < 0 for v in pe["scores"].values())
    assert pe["raw"] == sum(pe["scores"].values())


def test_crush_iv_is_a_hard_skip_and_sit_out() -> None:
    snap = expansion_snapshot()
    row0 = snap.chain[6]  # ATM row (i=0 of range(-6,7))
    assert row0.strike == snap.atm_strike
    crushed_chain = tuple(
        replace(
            r,
            ce=replace(r.ce, iv=8.0) if r.ce else None,
            pe=replace(r.pe, iv=8.0) if r.pe else None,
        )
        if r.strike == snap.atm_strike
        else r
        for r in snap.chain
    )
    snap2 = replace(snap, chain=crushed_chain, baselines=replace(snap.baselines, regime="C"))
    card = run_signal(snap2, cfg())
    assert card["verdict"] == "SKIP"
    assert card["sit_out"] is True
    assert "d1_iv_crush" in card["sides_detail"]["CE"]["hard_skips"]


# -- params contract (F-109) ------------------------------------------


def test_require_iof_config_refuses_when_a_block_is_missing() -> None:
    partial = {k: v for k, v in _CFG_RAW.items() if k != "clusters"}
    with pytest.raises(IofParamsIncomplete, match="clusters"):
        require_iof_config(partial, underlying="NIFTY", stamp="s")


def test_require_iof_config_refuses_an_unknown_index() -> None:
    with pytest.raises(IofParamsIncomplete, match="GOLD"):
        require_iof_config(_CFG_RAW, underlying="GOLD", stamp="s")


def test_require_iof_config_builds_and_stamps() -> None:
    c = require_iof_config(_CFG_RAW, underlying="NIFTY", stamp="abc123")
    assert c["_stamp"] == "abc123"
    assert c["tiers"]["table"][0] == [26, 33, "ENTER", 2, 1]
    assert c["dims"]["d1"]["b1"] == -5.0


# -- the strategy adapter -------------------------------------------


def _ctx(**over: Any) -> SessionContext:
    return SessionContext(
        trade_date=datetime(2026, 8, 14).date(),
        underlying="NIFTY",
        config_stamp="stamp01",
        lot_size=65,
        session_capital=200_000.0,
        params=over.get("params", _CFG_RAW),
        baselines=over.get("baselines"),
    )


def test_strategy_refuses_to_start_without_params() -> None:
    with pytest.raises(IofParamsIncomplete):
        IofStrategy().on_session_start(_ctx(params={}))


def test_strategy_starts_with_the_real_block() -> None:
    state = IofStrategy().on_session_start(_ctx())
    assert state.data["bracket_lots"] == 10
    assert IofStrategy().cleared_modes() == frozenset({Mode.PAPER})
    assert {"atm_strike", "atm_broker_greeks"} <= IofStrategy().required_features().required


def _fw_snapshot() -> tuple[Snapshot, FeatureFrame]:
    """A framework Snapshot mirroring the expansion mock's ATM leg."""
    exp = expansion_snapshot()
    atm = exp.atm_strike
    chain: dict[tuple[float, str], Any] = {}
    from algoframework.core.contracts import OptionQuote as FwQuote

    for row in exp.chain:
        for opt, q in (("CE", row.ce), ("PE", row.pe)):
            if q is None:
                continue
            chain[(row.strike, opt)] = FwQuote(
                security_id=f"S-{int(row.strike)}-{opt}",
                underlying="NIFTY",
                strike=row.strike,
                option_type=opt,  # type: ignore[arg-type]
                expiry=datetime(2026, 8, 21).date(),
                ltp=q.ltp,
                prev_close=q.prev_close,
                bid=q.bid,
                ask=q.ask,
                bid_qty=int(q.bid_qty),
                ask_qty=int(q.ask_qty),
                oi=int(q.oi),
                oi_prev=int(q.oi_prev),
                volume=int(q.volume),
                iv_broker=None,
                ts_exchange=None,
                ts_receive=exp.taken_at,
            )
    opt_candles = {
        f"opt:{int(atm)}:CE": tuple(
            FwCandle(
                ts_open=c.ts or exp.taken_at,
                ts_close=c.ts or exp.taken_at,
                open=c.o,
                high=c.h,
                low=c.low,
                close=c.c,
                volume=int(c.volume),
            )
            for c in exp.option_candles_5m[(atm, "CE")]
        ),
    }
    snap = Snapshot(
        underlying="NIFTY",
        spot=exp.spot,
        vix=17.0,
        chain=chain,
        candles=opt_candles,
        market_mode=MarketMode.NORMAL,
        ts=exp.taken_at,
        source_caps=SourceCapabilities(name="t", granularity=None, fields={}),
    )
    greeks = {
        "ce": {"iv": 15.9, "delta": 0.45, "gamma": 0.001, "vega": 2.0, "theta": -0.05},
        "pe": {"iv": 14.9, "delta": -0.35, "gamma": 0.001, "vega": 2.0, "theta": -0.05},
    }
    frame = FeatureFrame(values={"atm_strike": atm, "atm_broker_greeks": greeks}, unavailable={})
    return snap, frame


def test_evaluate_flattens_every_dimension_into_reasoning() -> None:
    s = IofStrategy()
    b = M.Baselines(
        iv_base_ce=15.0,
        iv_base_pe=14.8,
        vix_base=17.0,
        vix_prev=16.0,
        hv30=16.0,
        y_high=24310.0,
        y_low=24080.0,
        y_close=24185.0,
        regime="A",
        regime_locked=True,
    )
    state = s.on_session_start(_ctx(baselines=b))
    snap, frame = _fw_snapshot()
    d = s.evaluate(snap, frame, state)
    r = d.reasoning
    assert set(r["scores_CE"]) == {f"d{i}" for i in range(1, 13)}
    assert set(r["scores_PE"]) == {f"d{i}" for i in range(1, 13)}
    assert "regime" in r and "tier" in r and "anti_traps" in r and "weighted_adj" in r
    assert r["scores_CE"]["d1"] == 5  # same as the pure-engine parity test


def test_a_live_card_opens_the_paper_bracket(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    s = IofStrategy()
    b = M.Baselines(
        iv_base_ce=15.0,
        iv_base_pe=14.8,
        vix_base=17.0,
        vix_prev=16.0,
        hv30=16.0,
        y_high=24310.0,
        y_low=24080.0,
        y_close=24185.0,
        regime="A",
        regime_locked=True,
    )
    state = s.on_session_start(_ctx(params={**_CFG_RAW, "paper_execute": True}, baselines=b))
    snap, frame = _fw_snapshot()
    d = s.evaluate(snap, frame, state)
    # The expansion snapshot is a clean live ENTER; the bracket is fixed.
    assert d.verdict is Verdict.ENTER
    assert d.side is not None and d.side.value == "CE"
    assert d.size_lots == 10
    assert d.live_eligible is True
    assert d.exit_plan is not None
    entry = d.reasoning["bracket"]["entry"]
    assert d.exit_plan.t1 == pytest.approx(entry + 4.0)
    assert d.exit_plan.backup_sl == pytest.approx(entry - 10.0)
    del monkeypatch


# -- the operator's side-divergence rule, 2026-09-27 -------------------
#
# |adj_CE - adj_PE| >= spread_rule.min_spread AND the chosen side's adj >
# spread_rule.min_side_score promotes the chosen side to a LIVE ENTER regardless of tier or decision band. Anti-traps still veto it. This is
# NOT an iof_v2 rule -- it is an operator instruction, and enabling it changes
# the config stamp, i.e. starts a new cohort (STRATEGY.md Part 5).


def _bands_out_of_reach(c: dict[str, Any]) -> dict[str, Any]:
    """Shift the decision table 100 points up so the expansion card, which
    otherwise scores a clean ENTER at adj 28, lands outside every band."""
    c = deepcopy(c)
    c["tiers"]["table"] = [
        [126, 133, "ENTER", 2, 1],
        [121, 125, "ENTER", 2, 1],
        [116, 120, "ENTER", 1, 1],
        [112, 115, "WATCH", 0, 0],
    ]
    return c


def test_the_spread_is_recorded_on_every_scored_card() -> None:
    card = run_signal(expansion_snapshot(), cfg())
    assert card["side_spread"] == abs(
        card["sides_detail"]["CE"]["adj"] - card["sides_detail"]["PE"]["adj"]
    )


def test_a_wide_spread_promotes_an_out_of_band_card_to_a_live_enter() -> None:
    c = _bands_out_of_reach(cfg())
    card = run_signal(expansion_snapshot(), c)
    assert card["side_spread"] == 22  # CE 28 vs PE 6
    assert card["spread_rule_fired"] is True
    assert card["verdict"] == "ENTER"
    assert card["live"] is True
    assert card["lots"] == 1  # the table awarded none -> spread_rule.lots floor
    assert any("spread rule" in r for r in card["reasons"])


def test_a_narrow_spread_leaves_the_verdict_alone() -> None:
    c = _bands_out_of_reach(cfg())
    c["spread_rule"]["min_spread"] = 50.0  # 22 no longer clears it
    card = run_signal(expansion_snapshot(), c)
    assert card["spread_rule_fired"] is False
    assert card["verdict"] == "SKIP"
    assert card["live"] is False


def test_a_spread_exactly_at_the_minimum_fires() -> None:
    """'At least 10' -- the spread edge is inclusive."""
    c = _bands_out_of_reach(cfg())
    c["spread_rule"]["min_spread"] = 22.0  # CE 28 vs PE 6 -> exactly 22
    card = run_signal(expansion_snapshot(), c)
    assert card["spread_rule_fired"] is True
    assert card["verdict"] == "ENTER"


def test_a_wide_spread_between_weak_sides_is_a_no_go() -> None:
    """The chosen side must itself score above min_side_score."""
    c = _bands_out_of_reach(cfg())
    c["spread_rule"]["min_side_score"] = 28.0  # CE adj 28 is not > 28
    card = run_signal(expansion_snapshot(), c)
    assert card["side_spread"] == 22
    assert card["spread_rule_fired"] is False
    assert card["verdict"] == "SKIP"
    assert card["live"] is False


def test_the_rule_can_be_switched_off() -> None:
    c = _bands_out_of_reach(cfg())
    c["spread_rule"]["enabled"] = False
    card = run_signal(expansion_snapshot(), c)
    assert card["spread_rule_fired"] is False
    assert card["verdict"] == "SKIP"


def test_an_anti_trap_still_vetoes_a_wide_spread() -> None:
    """STRATEGY.md Step 12: anti-traps can only restrict, never promote."""
    c = _bands_out_of_reach(cfg())
    c["antitrap"]["at4_dirmove_pct"] = 100.0  # AT4 now fires on this card
    card = run_signal(expansion_snapshot(), c)
    assert card["at"]["at4"] is True
    assert card["spread_rule_fired"] is False
    assert card["verdict"] == "SKIP"
    assert card["live"] is False
    assert any("blocked by anti-trap" in r for r in card["reasons"])


def test_the_rule_never_rescues_a_hard_skipped_leg() -> None:
    """A hard skip says the leg is untradeable; a score spread cannot undo it."""
    snap = expansion_snapshot()
    crushed = tuple(
        replace(
            r,
            ce=replace(r.ce, iv=8.0) if r.ce else None,
            pe=replace(r.pe, iv=8.0) if r.pe else None,
        )
        if r.strike == snap.atm_strike
        else r
        for r in snap.chain
    )
    card = run_signal(replace(snap, chain=crushed), _bands_out_of_reach(cfg()))
    assert card["verdict"] == "SKIP"
    assert card["spread_rule_fired"] is False
    assert card["side_spread"] is not None  # still logged for the both-sides CSV


# -- the operator's one-sided dominance rule, 2026-10-14 (F-121) ---------
#
# An ADDITIONAL trigger beside the spread rule: the chosen side's adj >
# dominance_rule.min_side_score AND the other side's adj <
# dominance_rule.max_other_score is a live ENTER on the chosen side. The
# expansion card scores CE 28 / PE 6, so these tests turn the spread rule off
# and move max_other_score around PE's 6.


def _dominance_only(c: dict[str, Any], *, max_other: float = 7.0) -> dict[str, Any]:
    c = _bands_out_of_reach(c)
    c["spread_rule"]["enabled"] = False
    c["dominance_rule"]["max_other_score"] = max_other
    return c


def test_a_dominant_side_promotes_an_out_of_band_card_to_a_live_enter() -> None:
    card = run_signal(expansion_snapshot(), _dominance_only(cfg()))
    assert card["dominance_rule_fired"] is True
    assert card["spread_rule_fired"] is False
    assert card["chosen"]["side"] == "CE"  # BUY CALL
    assert card["verdict"] == "ENTER"
    assert card["live"] is True
    assert card["lots"] == cfg()["conviction"]["live_max_lots"]  # 10, capped
    assert any("dominance rule:" in r for r in card["reasons"])


def test_the_shipped_numbers_do_not_fire_when_the_other_side_is_not_below_2() -> None:
    c = _bands_out_of_reach(cfg())
    c["spread_rule"]["enabled"] = False
    card = run_signal(expansion_snapshot(), c)  # PE adj 6 is not < 2
    assert card["dominance_rule_fired"] is False
    assert card["verdict"] == "SKIP"
    assert card["live"] is False


def test_the_other_side_edge_is_strict() -> None:
    card = run_signal(expansion_snapshot(), _dominance_only(cfg(), max_other=6.0))
    assert card["dominance_rule_fired"] is False
    assert card["verdict"] == "SKIP"


def test_the_dominant_side_edge_is_strict() -> None:
    c = _dominance_only(cfg())
    c["dominance_rule"]["min_side_score"] = 28.0  # CE adj 28 is not > 28
    card = run_signal(expansion_snapshot(), c)
    assert card["dominance_rule_fired"] is False
    assert card["verdict"] == "SKIP"


def test_the_dominance_rule_can_be_switched_off() -> None:
    c = _dominance_only(cfg())
    c["dominance_rule"]["enabled"] = False
    card = run_signal(expansion_snapshot(), c)
    assert card["dominance_rule_fired"] is False
    assert card["verdict"] == "SKIP"


def test_an_anti_trap_still_vetoes_a_dominant_side() -> None:
    c = _dominance_only(cfg())
    c["antitrap"]["at4_dirmove_pct"] = 100.0  # AT4 now fires on this card
    card = run_signal(expansion_snapshot(), c)
    assert card["at"]["at4"] is True
    assert card["dominance_rule_fired"] is False
    assert card["verdict"] == "SKIP"
    assert card["live"] is False
    assert any("dominance rule" in r and "blocked by anti-trap" in r for r in card["reasons"])


def test_both_rules_firing_record_both_reasons() -> None:
    c = _dominance_only(cfg())
    c["spread_rule"]["enabled"] = True
    card = run_signal(expansion_snapshot(), c)
    assert card["spread_rule_fired"] is True
    assert card["dominance_rule_fired"] is True
    assert card["live"] is True
    reason = card["conviction"]["reason"]
    assert "spread rule:" in reason and "dominance rule:" in reason


def test_the_dominance_rule_never_rescues_a_hard_skipped_leg() -> None:
    snap = expansion_snapshot()
    crushed = tuple(
        replace(
            r,
            ce=replace(r.ce, iv=8.0) if r.ce else None,
            pe=replace(r.pe, iv=8.0) if r.pe else None,
        )
        if r.strike == snap.atm_strike
        else r
        for r in snap.chain
    )
    card = run_signal(replace(snap, chain=crushed), _dominance_only(cfg()))
    assert card["verdict"] == "SKIP"
    assert card["dominance_rule_fired"] is False


def test_the_shipped_config_carries_the_operators_numbers() -> None:
    c = cfg()
    assert c["spread_rule"] == {
        "enabled": True,
        "min_spread": 10.0,
        "min_side_score": 15.0,
        "lots": 1,
    }
    assert c["dominance_rule"] == {
        "enabled": True,
        "min_side_score": 12.0,
        "max_other_score": 2.0,
        "lots": 10,
    }
    assert c["ladder"] == {
        "enabled": True,
        "lots": 10,
        "target_rupees": 3.0,
        "stop_rupees": 8.0,
        "max_adds": 3,
        "strike_selection": "atm",
    }
    assert c["hard_skip_dip_rule"] == {
        "enabled": True,
        "min_spread": 15.0,
        "min_side_score": 0.0,
        "min_fall_rupees": 5.0,
        "lookback_s": 300,
        "never_override": ["d3_illiquid"],
    }


# -- the operator's hard-skip dip rule, 2026-10-23 (F-123) ---------------
#
# Both sides hard-skipped, |adj_CE - adj_PE| >= 15, the higher side's adj > 0,
# no d3_illiquid, no anti-trap / AT4 / regime C -> the card carries a
# `dip_watch` the paper books act on tick by tick. The card stays SKIP. The
# crushed expansion card scores CE 23 / PE 2, both d1_iv_crush, regime A.


def _crushed_snapshot() -> M.Snapshot:
    snap = expansion_snapshot()
    crushed = tuple(
        replace(
            r,
            ce=replace(r.ce, iv=8.0) if r.ce else None,
            pe=replace(r.pe, iv=8.0) if r.pe else None,
        )
        if r.strike == snap.atm_strike
        else r
        for r in snap.chain
    )
    return replace(snap, chain=crushed)


def test_both_sides_hard_skipped_with_a_wide_spread_arms_a_dip_watch() -> None:
    card = run_signal(_crushed_snapshot(), cfg())
    assert card["dip_watch"] == {
        "side": "CE",
        "adj": 23,
        "other_adj": 2,
        "spread": 21,
        "min_fall_rupees": 5.0,
        "lookback_s": 300.0,
    }
    assert card["verdict"] == "SKIP"  # the books buy on the tick, not the scan
    assert card["live"] is False
    assert any(r.startswith("dip rule CE adj=23 / PE adj=2:") for r in card["reasons"])


def test_the_dip_rule_spread_edge_is_inclusive() -> None:
    c = deepcopy(cfg())
    c["hard_skip_dip_rule"]["min_spread"] = 21.0  # 23 vs 2 -> exactly 21
    assert run_signal(_crushed_snapshot(), c)["dip_watch"] is not None
    c["hard_skip_dip_rule"]["min_spread"] = 21.5
    assert run_signal(_crushed_snapshot(), c)["dip_watch"] is None


def test_the_dip_rule_needs_a_positive_chosen_side() -> None:
    c = deepcopy(cfg())
    c["hard_skip_dip_rule"]["min_side_score"] = 23.0  # CE adj 23 is not > 23
    assert run_signal(_crushed_snapshot(), c)["dip_watch"] is None


def test_the_dip_rule_never_overrides_a_listed_skip() -> None:
    c = deepcopy(cfg())
    c["hard_skip_dip_rule"]["never_override"] = ["d3_illiquid", "d1_iv_crush"]
    card = run_signal(_crushed_snapshot(), c)
    assert card["dip_watch"] is None
    assert any("d1_iv_crush is never overridden" in r for r in card["reasons"])


def test_an_anti_trap_blocks_the_dip_rule() -> None:
    c = deepcopy(cfg())
    c["antitrap"]["at6_vv_min"] = 1e12  # AT6 kinetic_fail now fires
    card = run_signal(_crushed_snapshot(), c)
    assert card["dip_watch"] is None
    assert any("dip rule CE" in r and "blocked by" in r and "AT6" in r for r in card["reasons"])


def test_the_dip_rule_can_be_switched_off() -> None:
    c = deepcopy(cfg())
    c["hard_skip_dip_rule"]["enabled"] = False
    card = run_signal(_crushed_snapshot(), c)
    assert card["dip_watch"] is None
    assert not any(r.startswith("dip rule") for r in card["reasons"])


def test_the_dip_rule_does_not_touch_a_card_with_a_viable_side() -> None:
    assert run_signal(expansion_snapshot(), cfg())["dip_watch"] is None


# -- the traded leg is NOT the scored leg (operator, 2026-09-27) --------
#
# "when we are monitoring data for signals we wanna use ATM, but whenever we are
# trading we wanna use +1 -1 strikes not the direct ATM ones cause it has more
# risk." Scoring is untouched; only the ladder's leg moves. See F-116.


def _fw_snapshot_with_chain(strikes: list[float], *, ltp: float = 100.0) -> Any:
    from datetime import date as _date

    from algoframework.core.contracts import OptionQuote as FwOptionQuote

    def q(strike: float, opt: Literal["CE", "PE"]) -> FwOptionQuote:
        return FwOptionQuote(
            security_id=f"{int(strike)}{opt}",
            underlying="NIFTY",
            strike=strike,
            option_type=opt,
            expiry=_date(2026, 10, 1),
            ltp=ltp,
            prev_close=ltp,
            bid=ltp - 0.5,
            ask=ltp + 0.5,
            bid_qty=100,
            ask_qty=100,
            oi=1_000_000,
            oi_prev=900_000,
            volume=1_000_000,
            iv_broker=14.0,
            ts_exchange=None,
            ts_receive=datetime(2026, 9, 28, 10, 15),
        )

    return Snapshot(
        underlying="NIFTY",
        spot=24_330.0,
        vix=17.0,
        chain={(k, o): q(k, o) for k in strikes for o in ("CE", "PE")},
        candles={},
        market_mode=MarketMode.NORMAL,
        ts=datetime(2026, 9, 28, 10, 15),
        source_caps=SourceCapabilities(name="t", granularity=None, fields={}),
    )


def test_a_ce_signal_trades_one_strike_below_atm() -> None:
    from algoframework.strategies.iof.strategy import _resolve_trade_leg

    snap = _fw_snapshot_with_chain([24_250.0, 24_300.0, 24_350.0])
    leg, why = _resolve_trade_leg(
        snap, cfg(), atm=24_300.0, side="CE", step=50.0, selection="itm_1"
    )
    assert why == ""
    assert leg is not None
    assert leg["strike"] == 24_250.0  # ITM for a call
    assert leg["offset_steps"] == -1
    assert leg["security_id"] == "24250CE"
    assert leg["entry"] == 100.0


def test_a_pe_signal_trades_one_strike_above_atm() -> None:
    from algoframework.strategies.iof.strategy import _resolve_trade_leg

    snap = _fw_snapshot_with_chain([24_250.0, 24_300.0, 24_350.0])
    leg, _ = _resolve_trade_leg(snap, cfg(), atm=24_300.0, side="PE", step=50.0, selection="itm_1")
    assert leg is not None
    assert leg["strike"] == 24_350.0  # ITM for a put
    assert leg["offset_steps"] == 1


def test_a_missing_offset_strike_refuses_and_never_falls_back_to_atm() -> None:
    from algoframework.strategies.iof.strategy import _resolve_trade_leg

    snap = _fw_snapshot_with_chain([24_300.0])  # ATM only -- no 24250
    leg, why = _resolve_trade_leg(
        snap, cfg(), atm=24_300.0, side="CE", step=50.0, selection="itm_1"
    )
    assert leg is None
    assert "no quote for 24250 CE" in why
    assert "24300" in why  # the reason names the ATM it was offset from


def test_an_unpriceable_offset_strike_refuses() -> None:
    """`dq.price_lo/price_hi` -- the strategy's own bounds, not a new number."""
    from algoframework.strategies.iof.strategy import _resolve_trade_leg

    snap = _fw_snapshot_with_chain([24_250.0, 24_300.0], ltp=0.05)  # below price_lo 0.5
    leg, why = _resolve_trade_leg(
        snap, cfg(), atm=24_300.0, side="CE", step=50.0, selection="itm_1"
    )
    assert leg is None
    assert "outside dq price bounds" in why


def test_the_selection_is_configurable_and_atm_is_still_reachable() -> None:
    from algoframework.strategies.iof.strategy import _resolve_trade_leg

    snap = _fw_snapshot_with_chain([24_250.0, 24_300.0, 24_350.0])
    for selection, expected in (("atm", 24_300.0), ("itm_1", 24_250.0), ("otm_1", 24_350.0)):
        leg, _ = _resolve_trade_leg(
            snap, cfg(), atm=24_300.0, side="CE", step=50.0, selection=selection
        )
        assert leg is not None and leg["strike"] == expected


def test_an_unknown_selection_refuses_rather_than_guessing() -> None:
    from algoframework.strategies.iof.strategy import _resolve_trade_leg

    snap = _fw_snapshot_with_chain([24_250.0, 24_300.0])
    leg, why = _resolve_trade_leg(
        snap, cfg(), atm=24_300.0, side="CE", step=50.0, selection="itm_2"
    )
    assert leg is None and "unknown ladder.strike_selection" in why


def test_scoring_still_reads_the_atm_row_only() -> None:
    """The offset must not touch a single dimension score."""
    card = run_signal(expansion_snapshot(), cfg())
    ce = card["sides_detail"]["CE"]
    assert [ce["scores"][f"d{i}"] for i in range(1, 13)] == [5, 4, 3, 1, 3, 2, 3, 3, 2, 3, 2, 1]
    assert card["atm_strike"] == 24_300.0
    assert card["entry_ref"] == card["chosen"]["quote"].ltp  # ATM quote, unchanged
