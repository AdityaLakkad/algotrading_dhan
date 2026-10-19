"""F-110: `run_paper` wires IOF's locked baseline + per-leg 5m candles + VIX.

These cover the three inputs the REST paper path did not supply before:

* `DhanRestSource.daily()` -- real daily history for hv30 / yesterday H/L/C.
* `_capture_iof_baseline` -- one chain read + daily bars -> a LOCKED
  `SessionBaselines`, persisted day-keyed so a restart reloads it.
* `_enrich_iof_snapshot` -- the `5m` / `opt:<atm>:CE|PE` series and the
  current VIX attached to each scanned snapshot, degrading silently when Dhan
  will not serve a series.
"""

from __future__ import annotations

import io
import json
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from algoframework.cli.run_paper import (
    _capture_iof_baseline,
    _enrich_iof_snapshot,
    _nearest_strike,
    log_ladder_event,
    tick_subscription,
)
from algoframework.core.clock import IST, SimClock
from algoframework.core.contracts import (
    Candle,
    MarketMode,
    OptionQuote,
    Snapshot,
    SourceCapabilities,
)
from algoframework.core.errors import DataError
from algoframework.data.sources.dhan_rest import HISTORICAL_URL, DhanRestSource
from algoframework.execution.paper_ladder import LadderEvent
from algoframework.observability.logging import configure

TRADE_DAY = datetime(2026, 9, 8, 9, 20, tzinfo=IST)
_CONFIG = Path(__file__).resolve().parents[2] / "config" / "framework.yaml"


def _real_iof_params() -> dict[str, Any]:
    raw = yaml.safe_load(_CONFIG.read_text())
    params: dict[str, Any] = raw["strategy_params"]["iof"]
    return params


# --------------------------------------------------------------------------
# DhanRestSource.daily()
# --------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.status_code = 200
        self._payload = payload
        self.text = "ok"

    def json(self) -> dict[str, Any]:
        return self._payload


class _FakeHttpx:
    """Captures the last request and replays a canned payload."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload
        self.last_url: str | None = None
        self.last_body: dict[str, Any] | None = None

    def post(self, url: str, *, json: dict[str, Any], headers: dict[str, str]) -> _FakeResponse:
        self.last_url = url
        self.last_body = json
        return _FakeResponse(self._payload)


def _daily_payload(n: int) -> dict[str, Any]:
    base = 24_000.0
    ts0 = int(datetime(2026, 8, 1, tzinfo=IST).timestamp())
    return {
        "open": [base + i for i in range(n)],
        "high": [base + i + 30 for i in range(n)],
        "low": [base + i - 25 for i in range(n)],
        "close": [base + i + 5 for i in range(n)],
        "volume": [1_000 + i for i in range(n)],
        "timestamp": [float(ts0 + i * 86_400) for i in range(n)],
    }


def test_daily_hits_historical_endpoint_and_day_stamps() -> None:
    fake = _FakeHttpx(_daily_payload(20))
    src = DhanRestSource("cid", "tok", clock=SimClock(TRADE_DAY), client=fake)  # type: ignore[arg-type]

    bars = src.daily(
        "13", segment="IDX_I", instrument="INDEX", start=date(2026, 8, 1), end=date(2026, 9, 8)
    )

    assert fake.last_url == HISTORICAL_URL
    assert fake.last_body is not None
    assert fake.last_body["expiryCode"] == 0
    assert "interval" not in fake.last_body
    assert fake.last_body["securityId"] == "13"
    assert len(bars) == 20
    # Daily bar: close stamp is open + one calendar day.
    assert (bars[0].ts_close - bars[0].ts_open) == timedelta(days=1)
    assert bars[0].ts_open.tzinfo is IST


# --------------------------------------------------------------------------
# Fakes for the run_paper helpers
# --------------------------------------------------------------------------


@dataclass
class _Q:
    iv_broker: float | None
    security_id: str


@dataclass
class _Chain:
    spot: float
    quotes: dict[tuple[float, str], _Q]


def _candle(ts: datetime, close: float, *, high: float, low: float) -> Candle:
    return Candle(
        ts_open=ts,
        ts_close=ts + timedelta(minutes=5),
        open=close,
        high=high,
        low=low,
        close=close,
        volume=1_000,
    )


class _NoThrottle:
    def time_until_ready(self) -> timedelta:
        return timedelta(0)


class _FakeSource:
    """Minimal stand-in exposing the three reads the helpers call."""

    def __init__(
        self,
        *,
        daily_by_sid: dict[str, tuple[Candle, ...]] | None = None,
        intraday_by_sid: dict[str, tuple[Candle, ...]] | None = None,
        chain: _Chain | None = None,
        raise_intraday_for: set[str] | None = None,
    ) -> None:
        self._daily = daily_by_sid or {}
        self._intraday = intraday_by_sid or {}
        self._chain = chain
        self._raise_intraday_for = raise_intraday_for or set()
        self.intraday_calls: list[str] = []
        self.chain_throttle = _NoThrottle()

    def daily(
        self, security_id: str, *, segment: str, instrument: str, start: date, end: date
    ) -> tuple[Candle, ...]:
        return self._daily.get(str(security_id), ())

    def candles(
        self,
        security_id: str,
        *,
        segment: str,
        instrument: str,
        interval: str,
        start: date,
        end: date,
    ) -> tuple[Candle, ...]:
        self.intraday_calls.append(str(security_id))
        if str(security_id) in self._raise_intraday_for:
            raise DataError("rate limited", reason="dhan_rate_limited")
        return self._intraday.get(str(security_id), ())

    def chain(self, scrip: int, expiry: date, *, underlying: str) -> _Chain:
        assert self._chain is not None
        return self._chain


def _daily_series(n: int, *, start: datetime, close0: float) -> tuple[Candle, ...]:
    out = []
    for i in range(n):
        ts = start + timedelta(days=i)
        out.append(
            _candle(ts, close0 + i * 10, high=close0 + i * 10 + 40, low=close0 + i * 10 - 40)
        )
    return tuple(out)


def _iof_params() -> dict[str, Any]:
    """Just the blocks `_capture_iof_baseline` touches directly."""
    return {
        "data": {"vix_security_id": 21, "candle_tf_min": 5},
        "regime": {
            "crush_iv_chg_pct": -10.0,
            "crush_vix_chg_pct": -7.0,
            "expand_vix_min": 16.0,
            "expand_require_vix_rising": True,
            "expand_require_range_break": True,
            "panic_override_vix": 20.0,
        },
    }


# --------------------------------------------------------------------------
# _nearest_strike
# --------------------------------------------------------------------------


def test_nearest_strike_ties_low() -> None:
    chain = {(100.0, "CE"): 1, (150.0, "CE"): 1, (200.0, "CE"): 1}
    assert _nearest_strike(chain, 175.0) == 150.0  # exact tie -> lower
    assert _nearest_strike(chain, 176.0) == 200.0
    assert _nearest_strike({}, 100.0) is None


# --------------------------------------------------------------------------
# _capture_iof_baseline
# --------------------------------------------------------------------------


def test_capture_iof_baseline_locks_and_persists(tmp_path: Path) -> None:
    clock = SimClock(TRADE_DAY)
    idx_daily = _daily_series(30, start=datetime(2026, 7, 25, tzinfo=IST), close0=23_500.0)
    # append a forming bar dated today -- must be excluded from "prior".
    idx_daily = (*idx_daily, _candle(TRADE_DAY, 24_600.0, high=24_650.0, low=24_550.0))
    vix_daily = _daily_series(5, start=datetime(2026, 9, 1, tzinfo=IST), close0=15.0)
    vix_5m = (_candle(TRADE_DAY, 17.5, high=17.6, low=17.4),)
    chain = _Chain(
        spot=24_310.0,
        quotes={
            (24_300.0, "CE"): _Q(iv_broker=18.2, security_id="ce1"),
            (24_300.0, "PE"): _Q(iv_broker=17.6, security_id="pe1"),
        },
    )
    src = _FakeSource(
        daily_by_sid={"13": idx_daily, "21": vix_daily},
        intraday_by_sid={"21": vix_5m},
        chain=chain,
    )

    b = _capture_iof_baseline(
        src,  # type: ignore[arg-type]
        "13",
        _real_iof_params(),
        underlying="NIFTY",
        expiry=date(2026, 9, 9),
        clock=clock,
        state_dir=tmp_path,
    )

    # ATM IV at the open, from the chain's ATM row.
    assert b.iv_base_ce == 18.2 and b.iv_base_pe == 17.6
    # Yesterday's bar is the last one strictly before today.
    y = _daily_series(30, start=datetime(2026, 7, 25, tzinfo=IST), close0=23_500.0)[-1]
    assert b.y_close == y.close and b.y_high == y.high and b.y_low == y.low
    assert b.hv30 is not None and b.hv30 > 0.0
    assert b.vix_base == 17.5
    # iof_v2 takes vix_daily[-2] LITERALLY (it assumes [-1] is today's partial
    # bar). With no today bar in the fixture that is the 2nd-from-last close.
    assert b.vix_prev == vix_daily[-2].close
    # regime classified once and LOCKED (persisted file present).
    assert b.regime in {"A", "B", "C"}
    assert (tmp_path / "session_20260908.json").exists()

    # A second call (a restart) reloads the SAME file -- it must not recapture
    # even if the market has moved.
    moved = _Chain(
        spot=24_800.0,
        quotes={
            (24_800.0, "CE"): _Q(iv_broker=99.0, security_id="ce9"),
            (24_800.0, "PE"): _Q(iv_broker=99.0, security_id="pe9"),
        },
    )
    src2 = _FakeSource(
        daily_by_sid={"13": idx_daily, "21": vix_daily},
        intraday_by_sid={"21": vix_5m},
        chain=moved,
    )
    b2 = _capture_iof_baseline(
        src2,  # type: ignore[arg-type]
        "13",
        _real_iof_params(),
        underlying="NIFTY",
        expiry=date(2026, 9, 9),
        clock=SimClock(TRADE_DAY + timedelta(hours=2)),
        state_dir=tmp_path,
    )
    assert b2.iv_base_ce == 18.2  # reloaded, not 99.0


def test_capture_iof_baseline_degrades_without_vix(tmp_path: Path) -> None:
    """No VIX security -> vix/regime stay None, everything else still captured."""
    clock = SimClock(TRADE_DAY)
    idx_daily = _daily_series(20, start=datetime(2026, 8, 10, tzinfo=IST), close0=24_000.0)
    chain = _Chain(
        spot=24_105.0,
        quotes={
            (24_100.0, "CE"): _Q(iv_broker=12.0, security_id="ce1"),
            (24_100.0, "PE"): _Q(iv_broker=12.5, security_id="pe1"),
        },
    )
    params = {"data": {}, "regime": _iof_params()["regime"]}
    src = _FakeSource(daily_by_sid={"13": idx_daily}, chain=chain)

    b = _capture_iof_baseline(
        src,  # type: ignore[arg-type]
        "13",
        params,
        underlying="NIFTY",
        expiry=date(2026, 9, 9),
        clock=clock,
        state_dir=tmp_path,
    )
    assert b.iv_base_ce == 12.0
    assert b.vix_base is None and b.vix_prev is None
    assert b.regime is None  # not classified without VIX -> engine falls back


def test_capture_iof_baseline_vix_prev_when_daily_has_today_bar(tmp_path: Path) -> None:
    """iof_v2's `vix_daily[-2]`: when the feed carries a partial today bar it
    resolves to yesterday's close -- the case iof_v2's rule was written for."""
    clock = SimClock(TRADE_DAY)
    idx_daily = _daily_series(20, start=datetime(2026, 8, 10, tzinfo=IST), close0=24_000.0)
    vix_prior = _daily_series(4, start=datetime(2026, 9, 2, tzinfo=IST), close0=13.0)
    vix_today = _candle(TRADE_DAY, 14.9, high=15.0, low=14.8)  # partial, dated today
    vix_daily = (*vix_prior, vix_today)
    chain = _Chain(
        spot=24_105.0,
        quotes={
            (24_100.0, "CE"): _Q(iv_broker=12.0, security_id="ce1"),
            (24_100.0, "PE"): _Q(iv_broker=12.5, security_id="pe1"),
        },
    )
    src = _FakeSource(
        daily_by_sid={"13": idx_daily, "21": vix_daily},
        intraday_by_sid={"21": (_candle(TRADE_DAY, 14.9, high=15.0, low=14.8),)},
        chain=chain,
    )

    b = _capture_iof_baseline(
        src,  # type: ignore[arg-type]
        "13",
        {"data": {"vix_security_id": 21}, "regime": _iof_params()["regime"]},
        underlying="NIFTY",
        expiry=date(2026, 9, 9),
        clock=clock,
        state_dir=tmp_path,
    )
    # vix_daily[-2] == the last real (yesterday) close, not the partial today one.
    assert b.vix_prev == vix_prior[-1].close
    assert b.vix_base == 14.9


# --------------------------------------------------------------------------
# _enrich_iof_snapshot
# --------------------------------------------------------------------------


def _snapshot(spot: float) -> Snapshot:
    q_ce = OptionQuote(
        security_id="ce1",
        underlying="NIFTY",
        strike=24_300.0,
        option_type="CE",
        expiry=date(2026, 9, 9),
        ltp=100.0,
        prev_close=95.0,
        bid=99.0,
        ask=101.0,
        bid_qty=50,
        ask_qty=50,
        oi=10_000,
        oi_prev=9_000,
        volume=1_000,
        iv_broker=18.0,
        ts_exchange=None,
        ts_receive=TRADE_DAY,
    )
    q_pe = OptionQuote(
        security_id="pe1",
        underlying="NIFTY",
        strike=24_300.0,
        option_type="PE",
        expiry=date(2026, 9, 9),
        ltp=90.0,
        prev_close=88.0,
        bid=89.0,
        ask=91.0,
        bid_qty=50,
        ask_qty=50,
        oi=11_000,
        oi_prev=10_000,
        volume=1_000,
        iv_broker=17.5,
        ts_exchange=None,
        ts_receive=TRADE_DAY,
    )
    return Snapshot(
        underlying="NIFTY",
        spot=spot,
        vix=None,
        chain={
            (24_300.0, "CE"): q_ce,
            (24_300.0, "PE"): q_pe,
            (24_400.0, "CE"): replace(q_ce, security_id="ce2", strike=24_400.0),
            (24_400.0, "PE"): replace(q_pe, security_id="pe2", strike=24_400.0),
        },
        candles={},
        market_mode=MarketMode.NORMAL,
        ts=TRADE_DAY,
        source_caps=SourceCapabilities(name="fake", granularity=timedelta(seconds=3), fields={}),
    )


def test_enrich_attaches_legs_index_and_vix() -> None:
    snap = _snapshot(24_310.0)
    idx_5m = (_candle(TRADE_DAY, 24_310.0, high=24_320.0, low=24_300.0),)
    ce_5m = (_candle(TRADE_DAY, 100.0, high=102.0, low=98.0),)
    pe_5m = (_candle(TRADE_DAY, 90.0, high=92.0, low=88.0),)
    vix_5m = (_candle(TRADE_DAY, 16.4, high=16.5, low=16.3),)
    src = _FakeSource(
        intraday_by_sid={"13": idx_5m, "ce1": ce_5m, "pe1": pe_5m, "21": vix_5m},
    )

    out = _enrich_iof_snapshot(snap, src, "13", "21", clock=SimClock(TRADE_DAY))  # type: ignore[arg-type]

    assert out.candles["5m"] == idx_5m
    assert out.candles["opt:24300:CE"] == ce_5m
    assert out.candles["opt:24300:PE"] == pe_5m
    assert out.vix == 16.4


def test_enrich_also_fetches_a_held_leg_that_is_no_longer_atm() -> None:
    """F-115: NIFTY's ATM drifted 2-5 strikes on 9 of 10 logged sessions. An
    open ladder must keep seeing its own leg's candles after spot walks away,
    or it silently stops checking its target and stop."""
    snap = _snapshot(24_410.0)  # ATM is now 24400, the ladder holds 24300 CE
    src = _FakeSource(
        intraday_by_sid={
            "13": (_candle(TRADE_DAY, 24_410.0, high=24_420.0, low=24_400.0),),
            "ce1": (_candle(TRADE_DAY, 100.0, high=102.0, low=98.0),),
            "ce2": (_candle(TRADE_DAY, 60.0, high=62.0, low=58.0),),
            "pe2": (_candle(TRADE_DAY, 140.0, high=142.0, low=138.0),),
        },
    )

    out = _enrich_iof_snapshot(
        snap,
        src,  # type: ignore[arg-type]
        "13",
        None,
        clock=SimClock(TRADE_DAY),
        extra_legs=((24_300.0, "CE"),),
    )

    assert "opt:24400:CE" in out.candles  # the current ATM, as always
    assert "opt:24300:CE" in out.candles  # and the leg still held
    assert out.candles["opt:24300:CE"][0].close == 100.0


def test_enrich_without_a_held_leg_fetches_only_the_atm() -> None:
    snap = _snapshot(24_410.0)
    src = _FakeSource(
        intraday_by_sid={
            "13": (_candle(TRADE_DAY, 24_410.0, high=24_420.0, low=24_400.0),),
            "ce1": (_candle(TRADE_DAY, 100.0, high=102.0, low=98.0),),
            "ce2": (_candle(TRADE_DAY, 60.0, high=62.0, low=58.0),),
            "pe2": (_candle(TRADE_DAY, 140.0, high=142.0, low=138.0),),
        },
    )
    out = _enrich_iof_snapshot(snap, src, "13", None, clock=SimClock(TRADE_DAY))  # type: ignore[arg-type]
    assert "opt:24400:CE" in out.candles
    assert "opt:24300:CE" not in out.candles


def test_enrich_degrades_when_a_series_is_refused() -> None:
    snap = _snapshot(24_310.0)
    idx_5m = (_candle(TRADE_DAY, 24_310.0, high=24_320.0, low=24_300.0),)
    src = _FakeSource(
        intraday_by_sid={"13": idx_5m},
        raise_intraday_for={"ce1", "pe1", "21"},  # legs + VIX unavailable
    )

    out = _enrich_iof_snapshot(snap, src, "13", "21", clock=SimClock(TRADE_DAY))  # type: ignore[arg-type]

    assert out.candles["5m"] == idx_5m
    assert "opt:24300:CE" not in out.candles
    assert out.vix is None  # refused, not fabricated


def test_enrich_noops_without_a_chain() -> None:
    snap = Snapshot(
        underlying="NIFTY",
        spot=24_310.0,
        vix=None,
        chain={},
        candles={},
        market_mode=MarketMode.NORMAL,
        ts=TRADE_DAY,
        source_caps=SourceCapabilities(name="fake", granularity=timedelta(seconds=3), fields={}),
    )
    src = _FakeSource()
    out = _enrich_iof_snapshot(snap, src, "13", "21", clock=SimClock(TRADE_DAY))  # type: ignore[arg-type]
    assert out is snap
    assert src.intraday_calls == []


def _ladder_event(kind: str) -> LadderEvent:
    return LadderEvent(
        ts=datetime(2026, 9, 29, 10, 18, tzinfo=IST),
        event=kind,
        side="CE",
        strike=22_850.0,
        price=112.5,
        lots=1,
        total_lots=1,
        avg_entry=112.5,
        target=115.5,
        stop=104.5,
        adds_used=0,
    )


def test_log_ladder_event_emits_the_kind_under_ladder_event() -> None:
    """Regression, 2026-09-29: ``log.info("paper ladder", event=...)`` collides
    with structlog's own ``event`` positional and raised TypeError on the
    ladder's first ENTRY, killing the paper session. Runs the real pipeline."""
    buf = io.StringIO()
    configure(stream=buf)
    log_ladder_event(_ladder_event("ENTRY"))
    line = json.loads(buf.getvalue().strip().splitlines()[-1])
    assert line["event"] == "paper ladder"
    assert line["ladder_event"] == "ENTRY"
    assert line["strike"] == 22_850.0


def test_log_ladder_event_keeps_none_as_null_not_zero() -> None:
    buf = io.StringIO()
    configure(stream=buf)
    ev = replace(_ladder_event("REFUSED"), strike=None, price=None, avg_entry=None)
    log_ladder_event(ev)
    line = json.loads(buf.getvalue().strip().splitlines()[-1])
    assert line["ladder_event"] == "REFUSED"
    assert line["price"] is None and line["pnl_rupees"] is None


def test_log_ladder_event_tags_which_book_it_came_from() -> None:
    buf = io.StringIO()
    configure(stream=buf)
    log_ladder_event(_ladder_event("TARGET"), book="tick")
    line = json.loads(buf.getvalue().strip().splitlines()[-1])
    assert line["book"] == "tick" and line["ladder_event"] == "TARGET"


def _chain_of(strikes: range) -> dict[tuple[float, str], OptionQuote]:
    base = _snapshot(24_300.0).chain[(24_300.0, "CE")]
    return {
        (float(k), side): replace(base, strike=float(k), option_type=side, security_id=f"{k}{side}")
        for k in strikes
        for side in ("CE", "PE")
    }


def test_tick_subscription_covers_both_sides_within_width_of_atm() -> None:
    chain = _chain_of(range(24_000, 24_650, 50))
    subs = tick_subscription(chain, 24_310.0, width=2)
    sids = {sid for _seg, sid in subs}
    assert sids == {
        f"{k}{s}" for k in (24_200, 24_250, 24_300, 24_350, 24_400) for s in ("CE", "PE")
    }
    assert all(seg == "NSE_FNO" for seg, _ in subs)


def test_tick_subscription_clips_at_the_chain_edge_and_skips_blank_ids() -> None:
    chain = _chain_of(range(24_000, 24_150, 50))
    chain[(24_050.0, "PE")] = replace(chain[(24_050.0, "PE")], security_id="")
    subs = tick_subscription(chain, 24_000.0, width=5)
    assert len(subs) == 5  # 3 strikes x 2 sides, minus the blank id


def test_tick_subscription_of_an_empty_chain_is_empty() -> None:
    assert tick_subscription({}, 24_000.0, width=5) == ()
