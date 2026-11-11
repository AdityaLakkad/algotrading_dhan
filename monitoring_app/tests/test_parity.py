"""The monitor's scorer must agree with the IOF strategy on every input.

The monitor never imports `algoframework` -- only this test does, as the
oracle. Randomised market states are fed to both `monitor.scoring.evaluate`
and `algoframework.strategies.iof.pipeline.run_signal`; every dimension score,
veto, anti-trap, tier, verdict, lot count and target must match.

Run with the trading repo's interpreter (it has the framework's deps):
    ../.venv/bin/python -m pytest tests -q
"""

from __future__ import annotations

import random
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(APP), str(APP.parent)]

iof = pytest.importorskip("algoframework.strategies.iof.pipeline")
M = pytest.importorskip("algoframework.strategies.iof.models")

from monitor import scoring  # noqa: E402
from monitor.config import Settings, load_params  # noqa: E402
from monitor.dhan import IST  # noqa: E402
from monitor.models import Bar, DayBaseline, Leg, MarketView  # noqa: E402

CFG = load_params(Settings())
STEP = 50.0


def _leg(rng: random.Random, strike: float, spot: float, side: str) -> Leg:
    intrinsic = max(0.0, (spot - strike) if side == "CE" else (strike - spot))
    ltp = round(intrinsic + rng.uniform(0.3, 250), 2)
    prev = 0.0 if rng.random() < 0.05 else round(ltp * rng.uniform(0.6, 1.5), 2)
    oi_prev = rng.choice([0, 5_000, 50_000, 300_000, 2_000_000, rng.randint(0, 9_000_000)])
    oi = max(0, int(oi_prev * rng.uniform(0.5, 1.6)) + rng.choice([0, 20_000, -20_000]))
    return Leg(
        ltp=ltp,
        prev_close=prev,
        oi=float(max(oi, 0)),
        oi_prev=float(oi_prev),
        bid=ltp - 0.05,
        ask=ltp + 0.05,
        bid_qty=float(rng.choice([0, 75, 650, 5000])),
        ask_qty=float(rng.choice([0, 75, 650, 20000])),
        volume=float(rng.choice([0, 50_000, 600_000, 3_000_000, 8_000_000])),
        iv=round(rng.uniform(5, 40) if rng.random() > 0.02 else rng.choice([0.0, 180.0]), 2),
        delta=round(rng.uniform(0.1, 0.8) * (1 if side == "CE" else -1), 3),
        security_id=f"{int(strike)}{side}",
    )


def _bars(rng: random.Random, start: datetime, n: int, px: float, vol: bool = True) -> tuple[Bar, ...]:
    out = []
    for i in range(n):
        o = px
        c = max(0.5, o + rng.uniform(-0.08, 0.08) * o)
        h, lo = max(o, c) * (1 + rng.uniform(0, 0.02)), min(o, c) * (1 - rng.uniform(0, 0.02))
        out.append(Bar(o, h, lo, c, float(rng.randint(0, 900_000)) if vol else 0.0, start + timedelta(minutes=5 * (i + 1))))
        px = c
    return tuple(out)


def _case(seed: int) -> MarketView:
    rng = random.Random(seed)
    spot = round(rng.uniform(21000, 26000), 2)
    atm_guess = round(spot / STEP) * STEP
    chain: dict[float, dict[str, Leg]] = {}
    for i in range(-8, 9):
        k = atm_guess + i * STEP
        legs = {s: _leg(rng, k, spot, s) for s in ("CE", "PE") if rng.random() > 0.08 or i == 0}
        if legs:
            chain[k] = legs
    atm = min(chain, key=lambda k: (abs(k - spot), k))
    chain[atm].setdefault("CE", _leg(rng, atm, spot, "CE"))
    chain[atm].setdefault("PE", _leg(rng, atm, spot, "PE"))
    day = date(2026, 9, 30)
    now = datetime(2026, 9, 30, 9, 15, tzinfo=IST) + timedelta(seconds=rng.randint(0, 6 * 3600 + 900))
    open_ = datetime(2026, 9, 30, 9, 15, tzinfo=IST)
    nbars = rng.choice([0, 1, 2, 3, 5, 8, 12])
    idx = _bars(rng, open_, nbars, spot)
    legs = {s: _bars(rng, open_, nbars, chain[atm][s].ltp) for s in ("CE", "PE") if rng.random() > 0.1}
    if rng.random() < 0.1 and legs.get("CE"):  # misaligned timestamps
        legs["CE"] = tuple(Bar(b.o, b.h, b.low, b.c, b.volume, None) for b in legs["CE"])
    base = None
    if rng.random() > 0.05:
        yc = spot * rng.uniform(0.98, 1.02)
        base = DayBaseline(
            trade_date=day, captured_at=open_,
            iv_base_ce=rng.choice([None, round(rng.uniform(5, 40), 2)]),
            iv_base_pe=round(rng.uniform(5, 40), 2),
            vix_base=12.0, vix_prev=rng.choice([None, round(rng.uniform(10, 22), 2)]),
            hv30=rng.choice([None, round(rng.uniform(8, 20), 2)]),
            y_high=round(yc * 1.004, 2), y_low=round(yc * 0.996, 2), y_close=round(yc, 2),
            regime=rng.choice([None, "A", "B", "C"]), base_late=False,
        )
    events: tuple[dict[str, object], ...] = ()
    if rng.random() < 0.03:
        events = ({"name": "RBI", "minutes_ahead": rng.choice([None, 30, 90])},)
    return MarketView(
        index="NIFTY", now=now, spot=spot, chain=chain, atm=atm, step=STEP,
        dte=rng.choice([0, 1, 2, 3, 5, 7, 9]), vix=rng.choice([0.0, round(rng.uniform(9, 24), 2)]),
        baseline=base, index_bars=idx, leg_bars=legs, expiry=day, events=events,
    )


def _breakout_case(seed: int) -> MarketView:
    """A state biased towards a clean live entry, so the conviction gate, the
    spread rule and the native targets get real coverage."""
    from dataclasses import replace

    v = _case(seed)
    rng = random.Random(-seed)
    side = rng.choice(["CE", "PE"])
    sign = 1 if side == "CE" else -1
    b = v.baseline or DayBaseline(
        trade_date=v.now.date(), captured_at=v.now, iv_base_ce=None, iv_base_pe=None, vix_base=None,
        vix_prev=None, hv30=None, y_high=None, y_low=None, y_close=None, regime=None, base_late=False)
    yc = v.spot * (1 - sign * rng.uniform(0.004, 0.012))
    base_iv = round(rng.uniform(10, 20), 2)
    b = replace(b, y_close=yc, y_high=max(yc, v.spot - 10) if side == "CE" else yc * 1.01,
                y_low=min(yc, v.spot + 10) if side == "PE" else yc * 0.99,
                iv_base_ce=base_iv, iv_base_pe=base_iv, vix_prev=13.0, hv30=rng.choice([15.0, 11.0]),
                regime=rng.choice(["A", "B", None]))
    leg = v.chain[v.atm][side]
    strong = replace(leg, iv=base_iv * rng.uniform(1.02, 1.12), prev_close=leg.ltp / rng.uniform(1.02, 1.2),
                     oi_prev=2_000_000.0, oi=2_000_000.0 * rng.uniform(1.0, 1.4), volume=8_000_000.0,
                     bid_qty=1000.0, ask_qty=900.0, delta=sign * rng.uniform(0.38, 0.52))
    chain = {k: dict(legs) for k, legs in v.chain.items()}
    chain[v.atm][side] = strong
    open_ = v.now.replace(hour=9, minute=15, second=0, microsecond=0)
    px, bars, idx = strong.ltp * 0.7, [], []
    for i in range(rng.choice([4, 7, 10])):
        o, c = px, px * rng.uniform(1.03, 1.08)
        ts = open_ + timedelta(minutes=5 * (i + 1))
        bars.append(Bar(o, c * 1.005, o * 0.998, c, 100_000.0 * (i + 1) ** 2, ts))
        idx.append(Bar(v.spot, v.spot + 5, v.spot - 5, v.spot + sign * 3, 0.0, ts))
        px = c
    now = open_ + timedelta(minutes=rng.randint(10, 200))
    return replace(v, chain=chain, baseline=b, vix=rng.choice([14.0, 17.0]), dte=rng.choice([4, 7, 9]),
                   leg_bars={**v.leg_bars, side: tuple(bars)}, index_bars=tuple(idx), now=now, events=())


def _to_framework(v: MarketView) -> object:
    def q(leg: Leg | None) -> object:
        if leg is None:
            return None
        return M.OptionQuote(ltp=leg.ltp, prev_close=leg.prev_close, oi=leg.oi, oi_prev=leg.oi_prev,
                             bid=leg.bid, ask=leg.ask, bid_qty=leg.bid_qty, ask_qty=leg.ask_qty,
                             volume=leg.volume, iv=leg.iv, delta=leg.delta, security_id=leg.security_id)

    def c(bars: tuple[Bar, ...]) -> tuple[object, ...]:
        return tuple(M.Candle(o=b.o, h=b.h, low=b.low, c=b.c, volume=b.volume, ts=b.ts) for b in bars)

    b = v.baseline
    z = M.num_or_zero
    fb = (
        M.Baselines(regime="B", regime_locked=False) if b is None else M.Baselines(
            iv_base_ce=z(b.iv_base_ce), iv_base_pe=z(b.iv_base_pe), vix_base=z(b.vix_base),
            vix_prev=z(b.vix_prev), hv30=z(b.hv30), y_high=z(b.y_high), y_low=z(b.y_low),
            y_close=z(b.y_close), regime=b.regime or "B", regime_locked=b.regime is not None,
        )
    )
    return M.Snapshot(
        index=v.index, taken_at=v.now, spot=v.spot,
        chain=tuple(M.ChainRow(strike=k, ce=q(legs.get("CE")), pe=q(legs.get("PE"))) for k, legs in sorted(v.chain.items())),
        atm_strike=v.atm, strike_step=v.step, dte=v.dte, vix=v.vix, baselines=fb,
        option_candles_5m={(v.atm, s): c(bars) for s, bars in v.leg_bars.items()},
        index_candles_5m=c(v.index_bars), events=v.events, expiry=v.expiry,
    )


def _compare(seed: int, make: object = None, cfg: dict | None = None) -> dict:
    cfg = cfg or CFG
    v = (make or _case)(seed)  # type: ignore[operator]
    mine = scoring.evaluate(v, cfg)
    ref = iof.run_signal(_to_framework(v), cfg)
    ctx = f"seed={seed}"
    assert mine["verdict"] == ref["verdict"], ctx
    assert mine["live"] == ref["live"], ctx
    assert mine["lots"] == ref["lots"], ctx
    assert mine["sit_out"] == ref["sit_out"], ctx
    assert mine.get("regime") == ref.get("regime"), ctx
    assert mine["reasons"] == ref["reasons"], ctx
    assert mine.get("spread_rule_fired", False) == ref.get("spread_rule_fired", False), ctx
    assert mine.get("dominance_rule_fired", False) == ref.get("dominance_rule_fired", False), ctx
    assert mine.get("dip_watch") == ref.get("dip_watch"), ctx
    if "sides_detail" in ref:
        for s in ("CE", "PE"):
            r, m = ref["sides_detail"][s], mine["sides"][s]
            assert m.scores == r["scores"], f"{ctx} {s}"
            assert m.vetoes == r["hard_skips"], f"{ctx} {s}"
            assert (m.raw, m.discount, m.adj) == (r["raw"], r["cluster_disc"], r["adj"]), f"{ctx} {s}"
            assert {k: d.note for k, d in m.dims.items()}.keys() == r["notes"].keys()
        assert mine["chosen"] == ref["chosen"]["side"], ctx
    if "tier" in ref:
        assert mine["tier"] == ref["tier"], ctx
        assert mine["weighted_adj"] == ref["weighted_adj"], ctx
        assert mine["risk_flags"] == ref["risk_flags"], ctx
        ra = ref["at"]
        assert mine["at"] == {k.upper(): ra[k] for k in ("at1", "at2", "at3", "at4", "at6", "at7")}, ctx
        assert mine["at7_dislocation_pct"] == ra["at7_dislocation_pct"], ctx
    if "targets" in ref:
        r = ref["targets"]
        assert {k: mine["targets"][k] for k in ("method", "t1", "t2", "t3", "sl", "spot_sl")} == {
            k: r[k] for k in ("method", "t1", "t2", "t3", "sl", "spot_sl")
        }, ctx
    return mine


@pytest.mark.parametrize("block", range(20))
def test_parity_random(block: int) -> None:
    for seed in range(block * 250, (block + 1) * 250):
        _compare(seed)


@pytest.mark.parametrize("block", range(8))
def test_parity_breakouts(block: int) -> None:
    for seed in range(block * 250, (block + 1) * 250):
        _compare(seed, _breakout_case)


def test_breakouts_reach_take() -> None:
    cards = [scoring.evaluate(_breakout_case(s), CFG) for s in range(2000)]
    assert sum(c["decision"] == "TAKE" for c in cards) > 50
    assert sum(bool(c.get("spread_rule_fired")) for c in cards) > 20
    assert sum(bool(c.get("dominance_rule_fired")) for c in cards) > 0


def _dip_friendly() -> dict:
    """The shipped dip rule arms on no random case (it needs both sides
    hard-skipped AND every anti-trap clear), so loosen it and the anti-traps
    the scorers share until the armed path is exercised too (F-123)."""
    from copy import deepcopy

    c = deepcopy(CFG)
    c["hard_skip_dip_rule"].update(min_spread=0.0, min_side_score=-100.0, never_override=[])
    c["antitrap"].update(at3_move_pct=-1.0, at4_d1_min=99, at6_vv_min=0.0, at6_d11_min=-99, at6_d2_min=-99)
    return c


def test_parity_dip_rule() -> None:
    cfg = _dip_friendly()
    cards = [_compare(s, cfg=cfg) for s in range(3000)]
    assert sum(c["dip_watch"] is not None for c in cards) > 20
    assert sum(any("dip rule" in r and "blocked by" in r for r in c["reasons"]) for c in cards) > 20


def test_verdicts_are_diverse() -> None:
    """Guard against a generator that only ever produces SKIP."""
    seen = {scoring.evaluate(_case(s), CFG)["decision"] for s in range(3000)}
    assert {"SKIP", "WATCH", "LOG-ONLY"} <= seen, seen


def test_async_matches_sync() -> None:
    import asyncio

    for seed in range(200):
        v = _case(seed)
        a = asyncio.run(scoring.evaluate_async(v, CFG))
        s = scoring.evaluate(v, CFG)
        assert (a["decision"], a["lots"], a["reasons"]) == (s["decision"], s["lots"], s["reasons"])
