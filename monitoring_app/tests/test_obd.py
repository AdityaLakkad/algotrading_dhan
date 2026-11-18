"""OBD v0.8.0 (F-126) -- acceptance tests (task spec s.8) and the forced-path
readiness test (s.7d step 6), on synthetic top-of-book quotes."""

from __future__ import annotations

import csv
import gzip
import importlib.util
import io
import json
import re
import subprocess
import sys
from collections import Counter
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

APP = Path(__file__).resolve().parent.parent
REPO = APP.parent
sys.path.insert(0, str(APP))

from monitor import obd, obd_stats  # noqa: E402
from monitor.dhan import IST  # noqa: E402
from monitor.models import Leg, MarketView  # noqa: E402
from monitor.obd_book import ObdBook, Quote, report, trade_cols  # noqa: E402
from monitor.scoring import Dim, SideResult  # noqa: E402

P = obd.load_params(REPO / "config" / "obd.yaml")
LIVE = {**P, "dry_run": False, "track_shadow": False, "track_baseline": False}
NOW = datetime(2026, 11, 18, 10, 10, tzinfo=IST)  # Wednesday; expiry 24 Nov -> DTE 6
EXPIRY = date(2026, 11, 24)
REF = Path(__file__).resolve().parent / "reference"
REPLAY = Path(__file__).resolve().parent / "fixtures" / "obd" / "both_sides_20261005_20261113.csv.gz"


def _materialise(tmp: Path, name: str) -> Path:
    p = tmp / f"{name}.py"
    p.write_bytes((REF / f"{name}.py.txt").read_bytes())
    return p


@pytest.fixture(scope="module")
def refdir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    d = tmp_path_factory.mktemp("reference")
    _materialise(d, "oppdiv_logic")
    _materialise(d, "obd_stats")
    return d


@pytest.fixture(scope="module")
def ref(refdir: Path) -> Any:
    spec = importlib.util.spec_from_file_location("oppdiv_logic", refdir / "oppdiv_logic.py")
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


# ---------------------------------------------------------------------------
# fixtures: a fake top-of-book and IOF cards
# ---------------------------------------------------------------------------


class Book:
    """A controllable quote store: set() publishes a new quote (new `recv`)."""

    def __init__(self) -> None:
        self.q: dict[tuple[float, str], Quote] = {}
        self.n = 0

    def set(self, side: str, bid: float, ask: float | None = None, *, strike: float = 24000.0,
            ask_qty: float = 5000, age: float = 0.5) -> None:
        self.n += 1
        ask = round(bid + 0.5, 2) if ask is None else ask
        self.q[(strike, side)] = Quote(security_id=f"{side}{strike:g}", bid=bid, ask=ask, ltp=ask, bid_qty=5000,
                                       ask_qty=ask_qty, age_s=age, recv=float(self.n))

    def __call__(self, strike: float, side: str) -> Quote | None:
        return self.q.get((strike, side))


def side(name: str, adj: int, *, bear: bool = False, d11: int = 1, veto: str | None = None) -> SideResult:
    dims = {f"d{i}": Dim(score=0, note="") for i in range(1, 13)}
    if bear:
        dims["d9"] = Dim(-2, "RR", "d9_bearish_candles")  # the engine's own flag, exactly as scored
    dims["d11"] = Dim(d11, "")
    if veto:
        dims["d1"] = Dim(0, "", veto)
    r = SideResult(side=name, leg=Leg(ltp=100.0), dims=dims, iv_chg=0.0, vol_velocity=0.0, move_pct=0.0,
                   dirmove=0.0, broke_high=False, broke_low=False, at1=False)
    r.raw = adj
    return r


_SPOT = [24000.0]


def card(ce: int = 15, pe: int = 6, *, ce_bear: bool = True, pe_bear: bool = False, ce_d11: int = 1,
         pe_d11: int = 1, ce_veto: str | None = None, regime: str = "B", verdict: str = "ENTER",
         spot: float | None = None, vix_chg: float = 1.0) -> dict[str, Any]:
    """Default: CE holds the higher score and prints the flag, D11 1 -> buy PE."""
    _SPOT[0] += 1.0  # a fresh spot every scan unless the test pins one (FEED_STALE)
    return {"verdict": verdict, "decision": "LOG-ONLY", "regime": regime, "sit_out": regime == "C",
            "spot": _SPOT[0] if spot is None else spot, "vix_chg": vix_chg,
            "sides": {"CE": side("CE", ce, bear=ce_bear, d11=ce_d11, veto=ce_veto),
                      "PE": side("PE", pe, bear=pe_bear, d11=pe_d11)}}


def view(now: datetime = NOW, expiry: date = EXPIRY) -> MarketView:
    return MarketView(index="NIFTY", now=now, spot=24010.0, chain={}, atm=24000.0, step=50.0,
                      dte=(expiry - now.date()).days, vix=14.0, baseline=None, expiry=expiry)


def mk(tmp: Path, p: dict[str, Any] = LIVE, q: Book | None = None, day: date = NOW.date()) -> tuple[ObdBook, Book]:
    q = q or Book()
    if not q.q:
        for s in ("CE", "PE"):
            q.set(s, 99.5, 100.0)
    return ObdBook(dict(p), tmp, "NIFTY", 65, day, quotes=q, spot=lambda: 24010.0), q


def rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open(newline="") as fh:
        return list(csv.DictReader(fh))


def at(m: float) -> datetime:
    return NOW + timedelta(minutes=m)


# ---------------------------------------------------------------------------
# 1. references
# ---------------------------------------------------------------------------


def test_1_reference_self_test_passes_unchanged(refdir: Path) -> None:
    out = subprocess.run([sys.executable, "-I", str(refdir / "oppdiv_logic.py")], capture_output=True, text=True,
                         check=True)
    assert out.stdout.strip().splitlines()[-1] == "ALL PASS 26/26"


def test_1_reference_stats_reproduce_the_7a_backtest_column(refdir: Path) -> None:
    out = subprocess.run([sys.executable, "-I", str(refdir / "obd_stats.py")], capture_output=True, text=True,
                         check=True).stdout
    for want in ("break-even win rate p* = 81.0%", "E=+2.40 pts/unit = Rs+156/lot", "SD 8.03 pts",
                 "76.0% .. 95.6%", "if true win rate is 0.90: 100", "+0.105 per win, -0.641 per loss",
                 "accept at +2.77, stop at -1.56", "straight losses from zero that trip the stop: 3",
                 "one full stop = 21.67 pts = Rs1409/lot", "Kelly at the LOWER bound of today's evidence (76.0%): 0.0%"):
        assert want in out, want


def test_1_ported_stats_match_the_reference_numbers() -> None:
    c = obd_stats.cost_pts(5, 65)
    pstar = obd_stats.breakeven_p(6.0, 20.0, 0.75, c)
    assert round(c, 2) == 0.92 and round(100 * pstar, 1) == 81.0
    assert round(obd_stats.expectancy(0.90, 6.0, 20.0, 0.75, c), 2) == 2.40
    assert round(obd_stats.trade_sd(0.90, 6.0, 20.0, 0.75), 2) == 8.03
    lo, hi = obd_stats.wilson(25, 28)
    assert (round(100 * lo, 1), round(100 * hi, 1)) == (76.0, 95.6)
    assert round(obd_stats.trades_needed(0.90, pstar)) == 100
    w, lo_, up, dn = obd_stats.sprt_constants(P)
    assert (round(w, 3), round(lo_, 3), round(up, 2), round(dn, 2)) == (0.105, 0.641, 2.77, -1.56)
    assert obd_stats.kelly(lo, 6.0, 20.0, 0.75, c) == 0.0
    e = obd_stats.expectancy(0.90, 6.0, 20.0, 0.75, c)
    assert round(e * 28 ** 0.5 / obd_stats.trade_sd(0.90, 6.0, 20.0, 0.75), 1) == 1.6


def test_1_shipped_params_equal_the_reference_values(ref: Any) -> None:
    for k, v in ref.P.items():
        assert P[k] == v, k


def test_1_port_reproduces_all_26_reference_checks() -> None:
    now = datetime(2026, 11, 18, 10, 10)
    S, N = True, False

    def t(cb: bool, pb: bool, sc: Any, sp: Any, n_: datetime, exp: bool, n: int, op: bool,
          d11: tuple[Any, Any] = (1, 1), so: bool = False) -> dict[str, Any]:
        return obd.check_trigger(cb, pb, sc, sp, d11[0], d11[1], n_, exp, n, op, so, P)

    c: list[bool] = []
    r = t(S, N, 15, 6, now, False, 0, False)
    c.append(r["ok"] and r["entry"] == "PE" and r["gap_class"] == "reversal" and r["gap8"])
    r = t(S, N, 15, 6, now, False, 0, False, d11=(2, 0))
    c.append((not r["ok"]) and r["shadow"] and r["reason"] == "SHADOW_TREND")
    c.append(t(S, N, 15, 6, now, False, 0, False, d11=(1, 3))["ok"])
    c.append(t(S, N, 15, 6, now, False, 0, False, d11=(None, 1))["reason"] == "D11_UNREADABLE")
    r = t(S, N, 12, 9, now, False, 0, False)
    c.append(r["ok"] and not r["gap8"])
    r = t(N, S, 5, 20, now, False, 0, False)
    c.append(r["ok"] and r["entry"] == "CE")
    r = t(S, N, 10, 19, now, False, 0, False)
    c.append((not r["ok"]) and r["shadow"] and r["reason"] == "SHADOW_CONFIRM")
    c.append(t(S, N, 10, 10, now, False, 0, False)["reason"] == "SHADOW_CONFIRM")
    c.append(t(S, S, 30, 10, now, False, 0, False)["reason"] == "BOTH_BEARISH")
    c.append(t(N, N, 30, 10, now, False, 0, False)["reason"] == "NO_BEARISH_CANDLE")
    c.append(t(S, N, None, 30, now, False, 0, False)["reason"] == "SCORE_UNREADABLE")
    r = t(S, N, 30, 10, now.replace(hour=12, minute=0), False, 0, False)
    c.append(r["shadow"] and r["reason"] == "SHADOW_OUTSIDE_WINDOW")
    c.append(t(S, N, 30, 10, now.replace(hour=11, minute=55), False, 0, False)["ok"])
    c.append(t(S, N, 30, 10, now, True, 0, False)["reason"] == "SHADOW_EXPIRY_DAY")
    c.append(t(S, N, 30, 10, now, False, 1, False)["ok"]
             and t(S, N, 30, 10, now, False, 2, False)["reason"] == "MAX_TRADES_TODAY")
    c.append(t(S, N, 30, 10, now, False, 0, True)["reason"] == "POSITION_OPEN")
    c.append(t(S, N, 30, 10, now, False, 1, False, so=True)["reason"] == "DAILY_STOP")
    T0 = datetime(2026, 11, 18, 10, 30)

    def run(path: list[float], lot: int = 65, step: int = 1) -> obd.Position:
        pos = obd.Position(lot, P)
        assert pos.open(T0, path[0], path[0], path[0])
        for i, px in enumerate(path[1:], 1):
            pos.on_quote(T0 + timedelta(minutes=step * i), px)
        return pos

    p = run([100, 103, 106.4])
    c.append(p.reason == "TARGET" and p.target == 106.0 and p.gross == 1950.0)
    p = run([100, 104.0, 105.9, 103.0], step=10)
    c.append(p.exit is None)
    p = run([100, 90.7, 84.0], step=5)
    c.append(p.exit is None)
    p = run([100, 79.8])
    c.append(p.reason == "SL" and p.stop == 80.0 and p.gross == -6565.0)
    p = run([100, 101, 102, 101, 101.5], step=20)
    c.append(p.reason == "TIME" and p.gross == 325.0)
    pos = obd.Position(65, {**P, "lots": 20})
    pos.open(T0, 100, 100, 100)
    pos.on_quote(T0 + timedelta(minutes=1), 106.2)
    c.append(pos.units == 1300 and pos.target == 106.0 and pos.stop == 80.0 and pos.gross == 7800.0)
    pos = obd.Position(65, P)
    c.append(not pos.open(T0, 100, 101.5, 101.5) and pos.entry is None)
    c.append(not pos.open(T0, 101, 101.6, 101.0))
    c.append(not obd.Position(65, P).open(T0, 38.0, 38.5, 38.5))
    assert len(c) == 26 and all(c), [i for i, x in enumerate(c) if not x]


# ---------------------------------------------------------------------------
# 3a. replay
# ---------------------------------------------------------------------------


def test_3a_replay_28_signals_on_10_days_and_14_trend_shadows_in_window() -> None:
    data = list(csv.DictReader(io.StringIO(gzip.decompress(REPLAY.read_bytes()).decode())))
    assert len(data) == 2151
    reasons: Counter[str] = Counter()
    days, trend_in_window = set(), 0
    for r in data:
        t = obd.trigger_from_csv_row(r, P)
        assert t is not None
        reasons[t["reason"]] += 1
        when = datetime.fromisoformat(r["ts_ist"])
        if t["ok"]:
            days.add(when.date())
        if t["reason"] == "SHADOW_TREND" and r["dte"] != "0" and time(9, 30) <= when.time() < time(12, 0):
            trend_in_window += 1
    assert reasons["OK"] == 28 and len(days) == 10 and trend_in_window == 14
    assert dict(reasons) == {"NO_BEARISH_CANDLE": 1657, "SHADOW_CONFIRM": 334, "SHADOW_TREND": 82,
                             "SHADOW_OUTSIDE_WINDOW": 32, "SHADOW_EXPIRY_DAY": 18, "OK": 28}


# ---------------------------------------------------------------------------
# 2. separation
# ---------------------------------------------------------------------------


def test_2_obd_lives_outside_framework_yaml_and_has_its_own_stamp() -> None:
    fw = yaml.safe_load((REPO / "config" / "framework.yaml").read_text())
    assert "obd" not in str(fw.get("strategy_params", {}).get("iof", {})).lower()
    s = obd.stamp(P)
    assert re.fullmatch(r"oppdiv-0\.8\.0-[0-9a-f]{12}", s)
    assert obd.stamp({**P, "lots": 20}) == s  # size is not a cohort boundary (s.10)
    assert obd.stamp({**P, "target_points": 8.0}) != s


def test_2_obd_writes_only_its_own_files_and_never_touches_the_card(tmp_path: Path) -> None:
    b, _ = mk(tmp_path)
    c = card(regime="C", verdict="SKIP")
    before = {k: v for k, v in c.items() if k != "sides"}
    b.on_scan(NOW, c, view())
    b.close()
    assert {k: v for k, v in c.items() if k != "sides"} == before
    names = sorted(p.name for p in (tmp_path / "20261118").iterdir())
    assert all(n.startswith("iof_obd_") for n in names), names


# ---------------------------------------------------------------------------
# 3 / 4. trades, shadows
# ---------------------------------------------------------------------------


def test_3_hard_skips_including_d9_itself_and_regime_c_produce_a_paper_trade(tmp_path: Path) -> None:
    b, _ = mk(tmp_path)
    r = b.on_scan(NOW, card(ce_veto="d1_iv_crush", regime="C", verdict="SKIP"), view())
    assert r["verdict"] == "PAPER TRADE" and r["reason"] == "OK" and r["entry_side"] == "PE"
    assert "d9_bearish_candles" in r["ce_hard_skips"] and r["regime"] == "C" and r["d11_ce"] == 1
    assert (r["sig_bid"], r["sig_ask"]) == (99.5, 100.0)
    t = b.traded_open()
    assert t is not None and t.status == "OPEN" and t.pos is not None and t.pos.entry == 100.0
    assert (t.pos.target, t.pos.stop, t.pos.units) == (106.0, 80.0, 325)
    assert "VERDICT: PAPER TRADE — BUY NIFTY 24000 PE (ATM) · 5 lots (325 units)" in r["card"]
    assert r["card"].startswith(f"OBD v0.8.0 · stamp {b.stamp} · PAPER / LOG-ONLY")


@pytest.mark.parametrize(("kw", "now", "expiry", "reason"), [
    ({"ce": 10, "pe": 19}, NOW, EXPIRY, "SHADOW_CONFIRM"),
    ({"ce_d11": 2}, NOW, EXPIRY, "SHADOW_TREND"),
    ({}, NOW.replace(hour=12, minute=0), EXPIRY, "SHADOW_OUTSIDE_WINDOW"),
    ({}, NOW, NOW.date(), "SHADOW_EXPIRY_DAY"),
])
def test_4_shadow_signal_logs_a_shadow_row_tracks_it_and_trades_nothing(
        tmp_path: Path, kw: dict[str, Any], now: datetime, expiry: date, reason: str) -> None:
    b, _ = mk(tmp_path, {**LIVE, "track_shadow": True})
    r = b.on_scan(now, card(**kw), view(now, expiry))
    assert r["verdict"] == "SHADOW" and r["reason"] == reason and b.traded_open() is None
    (t,) = b.open
    assert t.book == reason and t.row["trade_id"] == r["trade_id"]
    assert r["card"].startswith(f"OBD SHADOW {now:%H:%M}  NIFTY  CE flagged · would buy PE 24000  ·  {reason}")


def test_shadow_runs_on_the_10s_path_to_its_own_exit_and_writes_a_row(tmp_path: Path) -> None:
    b, q = mk(tmp_path, {**LIVE, "track_shadow": True})
    b.on_scan(NOW, card(ce_d11=2), view())
    m = 0.0
    while m <= 61:
        q.set("PE", 101.0, 101.5)
        b.on_timer(at(m))
        m += 1 / 6
    (tr,) = rows(b.paths["trades"])
    assert tr["book"] == "SHADOW_TREND" and tr["exit_reason"] == "TIME" and tr["h_reason"] == "TIME"
    assert {r["phase"] for r in rows(b.paths["ticks"])} == {"SHADOW"}


def test_dry_run_logs_the_paper_trade_card_but_opens_nothing(tmp_path: Path) -> None:
    b, _ = mk(tmp_path, {**LIVE, "dry_run": True})
    r = b.on_scan(NOW, card(), view())
    assert r["verdict"] == "PAPER TRADE" and r["reason"] == "DRY_RUN" and b.open == []
    assert "(DRY RUN — no position opened)" in r["card"]


# ---------------------------------------------------------------------------
# feed guard and missing data
# ---------------------------------------------------------------------------


def test_feed_guard_codes(tmp_path: Path) -> None:
    b, q = mk(tmp_path)
    b.on_scan(NOW, card(spot=24100.0, ce_bear=False), view())
    assert b.on_scan(at(5), card(spot=24100.0), view(at(5)))["reason"] == "FEED_STALE"
    assert b.on_scan(at(10), card(vix_chg=-100.0), view(at(10)))["reason"] == "VIX_FEED_DEAD"
    r = b.on_scan(at(15), {"verdict": "SKIP", "sides": {}, "spot": 24200.0}, view(at(15)))
    assert r["reason"] == "MISSING_REQUIRED_DATA" and r["feed_codes"] == "MISSING_REQUIRED_DATA"
    q.set("PE", 99.5, 100.0, age=15.0)
    assert b.on_scan(at(20), card(), view(at(20)))["reason"] == "QUOTE_STALE"
    del q.q[(24000.0, "PE")]
    r = b.on_scan(at(25), card(), view(at(25)))
    assert r["reason"] == "COULD_NOT_READ_QUOTE" and "COULD NOT READ quote PE 24000" in r["card"]
    assert b.traded_open() is None


def test_premium_floor(tmp_path: Path) -> None:
    q = Book()
    q.set("PE", 37.8, 38.0)
    b, _ = mk(tmp_path, q=q)
    assert b.on_scan(NOW, card(), view())["reason"] == "PREMIUM_TOO_LOW" and b.open == []


# ---------------------------------------------------------------------------
# entry fills (real ask, slices, never chase)
# ---------------------------------------------------------------------------


def test_fill_in_slices_of_a_quarter_of_the_displayed_ask(tmp_path: Path) -> None:
    q = Book()
    q.set("PE", 99.5, 100.0, ask_qty=600)  # 25% = 150 units per quote
    b, _ = mk(tmp_path, q=q)
    b.on_scan(NOW, card(), view())
    t = b.traded_open()
    assert t is not None and t.status == "PENDING" and t.slices == [(100.0, 150)]
    b.on_tick(24000.0, "PE", at(0.1))  # the SAME quote again: not sliced twice
    assert len(t.slices) == 1
    q.set("PE", 99.6, 100.1, ask_qty=600)
    b.on_tick(24000.0, "PE", at(0.2))
    q.set("PE", 99.7, 100.2, ask_qty=600)
    b.on_tick(24000.0, "PE", at(0.3))
    assert t.status == "OPEN" and t.slices == [(100.0, 150), (100.1, 150), (100.2, 25)]
    assert t.pos is not None and t.pos.entry == round((100 * 150 + 100.1 * 150 + 100.2 * 25) / 325, 2)
    assert [e["event"] for e in rows(b.paths["events"])] == ["SIGNAL", "SLICE", "SLICE", "SLICE", "ENTRY"]


def test_wide_spread_waits_and_ran_away_ask_is_never_chased_then_no_fill(tmp_path: Path) -> None:
    q = Book()
    q.set("PE", 98.5, 100.0)  # spread 1.5
    b, _ = mk(tmp_path, q=q)
    b.on_scan(NOW, card(), view())
    q.set("PE", 100.1, 100.6)  # ask 100.6 > 100.0 + 0.5
    b.on_tick(24000.0, "PE", at(1))
    t = b.traded_open()
    assert t is not None and t.status == "PENDING"
    b.on_timer(at(5))
    (tr,) = rows(b.paths["trades"])
    assert tr["exit_reason"] == "NO_FILL" and tr["entry_px"] == "" and b.traded_open() is None
    assert "NO_FILL" in [e["event"] for e in rows(b.paths["events"])]


def test_partial_fill_at_window_end_opens_what_filled(tmp_path: Path) -> None:
    q = Book()
    q.set("PE", 99.5, 100.0, ask_qty=400)  # 100 units only
    b, _ = mk(tmp_path, q=q)
    b.on_scan(NOW, card(), view())
    b.on_timer(at(5))
    t = b.traded_open()
    assert t is not None and t.status == "OPEN" and t.pos is not None and t.pos.units == 100
    assert t.row["fill_slices"] == 1


# ---------------------------------------------------------------------------
# forced paths (readiness step 6): TARGET, SL + slippage, TIME, EOD, UNRESOLVED
# ---------------------------------------------------------------------------


def run_timer(b: ObdBook, q: Book, until: float, bid: float, start: float = 0.0) -> list[dict[str, str]]:
    m = start
    while m <= until:
        q.set("PE", bid, bid + 0.5)
        b.on_timer(at(m))
        m += 1 / 6
    return rows(b.paths["trades"])


def test_target_fills_at_target_and_the_path_runs_15_minutes_after_exit(tmp_path: Path) -> None:
    b, q = mk(tmp_path)
    b.on_scan(NOW, card(), view())
    q.set("PE", 106.4, 106.9)
    b.on_tick(24000.0, "PE", at(1))
    (t,) = b.open
    assert t.row["exit_reason"] == "TARGET" and t.row["exit_px"] == 106.0 and t.row["trigger_bid"] == 106.4
    # statutory charges only (s.6 rates): ~Rs128 on 325 units at Rs100 -> 0.39 pts/unit. The spread
    # is not a cost line here: it is already inside the ask entry / bid exit.
    assert t.row["gross_pts"] == 6.0 and t.row["cost_pts"] == pytest.approx(0.393, abs=0.002)
    (tr,) = run_timer(b, q, 62, 104.0, start=1.1)
    assert tr["book"] == "TRADED" and tr["exit_reason"] == "TARGET" and tr["sec_to_plus6"] == "60.0"
    assert tr["a_reason"] == "TARGET" and tr["f_reason"] == "TARGET" and tr["h_reason"] == "TIME"
    assert tr["i_reason"] == "TRAIL"  # armed at +Rs1000, trailed, crossed at the bid
    phases = Counter(r["phase"] for r in rows(b.paths["ticks"]))
    assert phases["POST_EXIT"] >= 85
    assert any("RESULT: TARGET   entry 100.00 -> exit 106.00   +6.00 pts" in c["text"] for c in b.cards)


def test_stop_fills_at_the_crossing_bid_records_slippage_and_arms_daily_stop(tmp_path: Path) -> None:
    b, q = mk(tmp_path)
    b.on_scan(NOW, card(), view())
    q.set("PE", 79.2, 79.7)
    b.on_tick(24000.0, "PE", at(3))
    (t,) = b.open
    assert t.row["exit_reason"] == "SL" and t.row["exit_px"] == 79.2 and t.row["stop_slippage_pts"] == 0.8
    assert b.stopped_out_today
    events = [e["event"] for e in rows(b.paths["events"])]
    assert "SL" in events and "DAILY_STOP" in events
    assert b.on_scan(at(10), card(), view(at(10)))["reason"] == "DAILY_STOP"
    assert any("DAILY_STOP armed — no more entries today" in c["text"] for c in b.cards)


def test_time_stop(tmp_path: Path) -> None:
    b, q = mk(tmp_path)
    b.on_scan(NOW, card(), view())
    q.set("PE", 101.0, 101.5)
    b.on_tick(24000.0, "PE", at(60))
    (t,) = b.open
    assert t.row["exit_reason"] == "TIME" and t.row["exit_px"] == 101.0


def test_eod_exit_at_1515(tmp_path: Path) -> None:
    b, q = mk(tmp_path, {**LIVE, "max_hold_min": 600})
    late = NOW.replace(hour=11, minute=55)
    b.on_scan(late, card(), view(late))
    q.set("PE", 100.5, 101.0)
    b.on_tick(24000.0, "PE", NOW.replace(hour=15, minute=15))
    (t,) = b.open
    assert t.row["exit_reason"] == "EOD" and t.row["exit_px"] == 100.5


def test_unresolved_when_the_leg_stops_quoting(tmp_path: Path) -> None:
    b, q = mk(tmp_path, {**LIVE, "max_hold_min": 600})
    late = NOW.replace(hour=11, minute=55)
    b.on_scan(late, card(), view(late))
    del q.q[(24000.0, "PE")]
    b.on_timer(NOW.replace(hour=15, minute=25))
    (tr,) = rows(b.paths["trades"])
    assert tr["exit_reason"] == "UNRESOLVED" and tr["exit_px"] == "" and tr["gross_pts"] == ""


def test_max_two_trades_and_no_stacking(tmp_path: Path) -> None:
    b, q = mk(tmp_path, {**LIVE, "stop_after_daily_stopout": False})
    b.on_scan(NOW, card(), view())
    assert b.on_scan(at(5), card(), view(at(5)))["reason"] == "POSITION_OPEN"
    q.set("PE", 106.0, 106.5)
    b.on_tick(24000.0, "PE", at(6))
    q.set("PE", 99.5, 100.0)
    assert b.on_scan(at(10), card(), view(at(10)))["reason"] == "OK"
    q.set("PE", 106.0, 106.5)
    b.on_tick(24000.0, "PE", at(11))
    assert b.on_scan(at(15), card(), view(at(15)))["reason"] == "MAX_TRADES_TODAY"


# ---------------------------------------------------------------------------
# 6. restart
# ---------------------------------------------------------------------------


def test_6_restart_resumes_entry_target_stop_and_excursions(tmp_path: Path) -> None:
    b, q = mk(tmp_path)
    b.on_scan(NOW, card(), view())
    q.set("PE", 97.0, 97.5)
    b.on_tick(24000.0, "PE", at(1))
    q.set("PE", 104.0, 104.5)
    b.on_tick(24000.0, "PE", at(2))
    t = b.traded_open()
    assert t is not None and t.pos is not None
    before = (t.pos.entry, t.pos.target, t.pos.stop, t.pos.mfe, t.pos.mae, t.pos.opened)
    b.close()
    again, _ = mk(tmp_path, q=q)
    t2 = again.traded_open()
    assert t2 is not None and t2.pos is not None
    assert (t2.pos.entry, t2.pos.target, t2.pos.stop, t2.pos.mfe, t2.pos.mae, t2.pos.opened) == before
    assert again.trades_today == 1
    q.set("PE", 105.0, 105.5)  # inside the levels: normal resumption
    again.on_tick(24000.0, "PE", at(3))
    q.set("PE", 106.1, 106.6)
    again.on_tick(24000.0, "PE", at(4))
    assert again.open[0].row["exit_reason"] == "TARGET"


def test_6_level_crossed_while_down_exits_as_recovered_and_stays_out_of_the_stats(tmp_path: Path) -> None:
    b, q = mk(tmp_path)
    b.on_scan(NOW, card(), view())
    b.close()
    q.set("PE", 107.0, 107.5)  # crossed the target while the app was down
    again, _ = mk(tmp_path, q=q)
    again.on_tick(24000.0, "PE", at(9))
    (t,) = again.open
    assert t.row["exit_reason"] == "RECOVERED_TARGET" and t.row["exit_px"] == 107.0
    assert again.closed_traded == [] and again.seq_score == 0.0


def test_previous_days_open_position_is_unresolved_in_that_days_file(tmp_path: Path) -> None:
    b, _ = mk(tmp_path)
    b.on_scan(NOW, card(), view())
    b.close()
    nxt, _ = mk(tmp_path, day=NOW.date() + timedelta(days=1))
    assert nxt.open == [] and nxt.trades_today == 0
    (tr,) = rows(tmp_path / "20261118" / "iof_obd_trades_20261118.csv")
    assert tr["exit_reason"] == "UNRESOLVED" and tr["exit_px"] == ""


# ---------------------------------------------------------------------------
# sequential score and halt
# ---------------------------------------------------------------------------


def test_three_straight_losses_halt_the_engine_and_the_halt_survives_restart(tmp_path: Path) -> None:
    p = {**LIVE, "stop_after_daily_stopout": False, "max_trades_per_index_day": 9}
    b, q = mk(tmp_path, p)
    for i in range(3):
        q.set("PE", 99.5, 100.0)
        b.on_scan(at(10 * i), card(), view(at(10 * i)))
        q.set("PE", 79.0, 79.5)
        b.on_tick(24000.0, "PE", at(10 * i + 1))
    _, l_, _, _ = obd_stats.sprt_constants(P)
    assert b.halted and round(b.seq_score, 6) == round(-3 * l_, 6)
    q.set("PE", 99.5, 100.0)
    r = b.on_scan(at(40), card(), view(at(40)))
    assert r["reason"] == "HALTED" and r["card"].startswith("OBD HALTED — review required")
    assert "HALT" in [e["event"] for e in rows(b.paths["events"])]
    b.close()
    again, _ = mk(tmp_path, p, q=q)
    assert again.halted


# ---------------------------------------------------------------------------
# baseline, day card, report, statistics
# ---------------------------------------------------------------------------


def test_baseline_samples_both_atm_legs_on_eligible_scans_only(tmp_path: Path) -> None:
    b, _ = mk(tmp_path, {**LIVE, "track_baseline": True})
    b.on_scan(NOW, card(ce_bear=False), view())
    assert sorted(t.side for t in b.open) == ["CE", "PE"] and {t.book for t in b.open} == {"BASELINE"}
    noon = NOW.replace(hour=12, minute=5)
    b.on_scan(noon, card(ce_bear=False), view(noon))
    assert len(b.open) == 2


def test_day_card_at_1545(tmp_path: Path) -> None:
    b, _ = mk(tmp_path)
    b.on_scan(NOW, card(ce_bear=False), view())
    b.on_timer(NOW.replace(hour=15, minute=45))
    (day,) = [c for c in b.cards if c["kind"] == "DAY"]
    assert day["text"].startswith(f"OBD DAY 18-Nov-2026 · stamp {b.stamp} · PAPER")
    assert "stamp to date: n = 0 closed" in day["text"]


def test_report_orders_books_and_shows_n_zero(tmp_path: Path) -> None:
    b, _ = mk(tmp_path)
    b.on_scan(NOW, card(ce_bear=False), view())
    b.close()
    rep = report(tmp_path, P, 65)
    (blk,) = rep["stamps"]
    assert [x["book"] for x in blk["books"]] == ["TRADED", "SHADOW_CONFIRM", "SHADOW_TREND",
                                                  "SHADOW_OUTSIDE_WINDOW", "SHADOW_EXPIRY_DAY", "BASELINE"]
    assert blk["books"][0]["closed"] == 0 and blk["books"][0]["expectancy_pts"] is None
    assert blk["stats"] == {"n": 0} and "81.0%" in rep["note"]


def test_stats_block_uses_assumed_costs_below_20_trades_and_measured_from_20() -> None:
    win = {"net_pts": 5.08, "cost_pts": 0.92, "exit_reason": "TARGET", "stop_slippage_pts": None}
    loss = {"net_pts": -21.0, "cost_pts": 0.92, "exit_reason": "SL", "stop_slippage_pts": 0.1}
    few = obd_stats.stats_block([win] * 9 + [loss], P, 65, 0.0)
    assert few["cost_basis"] == "assumed" and few["stop_slip_pts"] == 0.75 and few["breakeven_p"] == 0.8101
    many = obd_stats.stats_block([win] * 25 + [loss] * 3, P, 65, 0.0)
    assert many["cost_basis"] == "measured" and many["stop_slip_pts"] == 0.1
    lo, hi = obd_stats.wilson(25, 28)
    assert many["wilson90"] == (round(lo, 4), round(hi, 4)) and many["kelly_at_lower"] == 0.0
    assert many["max_lots"] is None


# ---------------------------------------------------------------------------
# 5. no order path; engine wiring
# ---------------------------------------------------------------------------


def test_5_no_order_placement_call_in_the_engine() -> None:
    banned = re.compile(r"place_?order|\.place\(|/orders|OrderManager|\b[Bb]roker\b|DhanRest|httpx|requests|websocket",
                        re.IGNORECASE)
    for f in ("obd.py", "obd_book.py", "obd_stats.py", "obd_ui.py"):
        assert not banned.search((APP / "monitor" / f).read_text()), f


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from monitor import engine as eng
    from monitor.config import Settings

    monkeypatch.setattr(eng, "load_credentials", lambda s: ("cid", "tok"))
    e = eng.Engine(Settings(data_dir=tmp_path / "data", paper_log_dir=tmp_path / "logs"))
    e._roll_day(NOW.date())
    yield e
    if e.obd is not None:
        e.obd.close()
    if e.paper is not None:
        e.paper.close()


def test_engine_quote_provider_reads_the_live_store(engine: Any) -> None:
    import time as _t

    t = _t.monotonic()
    engine._legs[(24000.0, "PE")] = {"security_id": ("777", t), "bid": (99.5, t), "ask": (100.0, t),
                                     "ltp": (99.8, t), "bid_qty": (650.0, t), "ask_qty": (1300.0, t)}
    q = engine._obd_quote(24000.0, "PE")
    assert (q.security_id, q.bid, q.ask, q.ltp, q.ask_qty) == ("777", 99.5, 100.0, 99.8, 1300.0) and q.age_s < 1
    engine._legs[(24000.0, "PE")]["bid"] = (None, t)  # the chain's "absent" -> no quote, not a guess
    assert engine._obd_quote(24000.0, "PE") is None


def test_engine_builds_obd_and_an_obd_failure_halts_obd_only(engine: Any) -> None:
    assert engine.obd is not None and engine.obd.stamp == obd.stamp(P)
    paper_before = engine.paper

    def boom() -> None:
        raise RuntimeError("bad quote")

    engine._obd_call(boom)
    assert engine.obd is None and "OBD HALTED" in engine.status["errors"]["obd"]
    assert engine.paper is paper_before
    engine._roll_day(NOW.date())
    assert engine.obd is None


def test_trade_columns_follow_the_spec_order() -> None:
    cols = trade_cols(P)
    assert cols[:31] == ["trade_id", "stamp", "book", "side", "strike", "expiry", "security_id", "lots", "units",
                         "sig_ts", "entry_ts", "fill_delay_sec", "entry_px", "entry_bid", "entry_ask", "target_px",
                         "stop_px", "exit_ts", "exit_px", "exit_reason", "trigger_bid", "stop_slippage_pts",
                         "held_sec", "gross_pts", "cost_pts", "net_pts", "net_rupees", "mfe_pts", "mae_pts",
                         "sec_to_plus6", "sec_to_plus8"]
    assert "a_reason" in cols and "i_net_pts" in cols


def test_state_file_is_written_with_counters(tmp_path: Path) -> None:
    b, _ = mk(tmp_path)
    b.on_scan(NOW, card(), view())
    st = json.loads((tmp_path / "iof_obd_state.json").read_text())
    assert st["stamp"] == b.stamp and st["trades_today"] == 1 and len(st["open"]) == 1


def test_slippage_stays_assumed_until_a_stop_has_been_measured() -> None:
    win = {"net_pts": 5.6, "cost_pts": 0.39, "exit_reason": "TARGET", "stop_slippage_pts": None}
    st = obd_stats.stats_block([win] * 22, P, 65, 0.0)  # 22 closed, no SL yet
    assert st["cost_basis"] == "measured" and st["cost_pts"] == 0.39
    assert st["slip_basis"] == "assumed" and st["stop_slip_pts"] == 0.75  # never a fabricated 0.0
