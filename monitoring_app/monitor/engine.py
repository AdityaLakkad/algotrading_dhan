"""The live engine: one asyncio loop, several concurrent tasks.

    feed      WebSocket FULL ticks -> live leg / spot / VIX store
    chain     REST option chain every ~3 s -> IV, delta, full-chain OI, ids
    candles   REST 5m bars (index, VIX, ATM CE/PE), fetched concurrently
    baseline  captured once per day (09:15 onwards), persisted
    score     re-evaluates the verdict every `score_every_s`, both sides and
              all 24 dimension calls dispatched concurrently
    day       purges other days' files and rolls over at midnight
    paper     the 5m-grid scan (09:30-15:25) driving the paper ladder book

Runs in a background thread (Streamlit owns the main thread). The UI only
reads `latest`, `status`, `series()` and `tape()`; it never touches the loop.
NO ORDERS: this engine has no way to place an order. The paper book
(`paper.py`) only simulates fills and writes logs.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time as _time
from collections import deque
from datetime import date, datetime, timedelta
from datetime import time as dtime
from typing import Any

from . import scoring
from .config import REPO_DIR, Settings, load_credentials, load_params
from .dhan import IST, SEG_FNO, SEG_IDX, DhanError, DhanFeed, DhanRest, Tick
from .models import Bar, DayBaseline, Leg, MarketView
from . import obd
from .obd_book import ObdBook, Quote
from .paper import PaperBook, PaperConfig, next_scan
from .store import History, baseline_path, db_path, load_baseline, purge_other_days, save_baseline

OPEN, CLOSE = dtime(9, 15), dtime(15, 30)
BASE_LATE_AFTER = dtime(9, 30)

# REST option-chain keys -> leg field names.
_CHAIN_KEYS = {
    "last_price": "ltp",
    "previous_close_price": "prev_close",
    "top_bid_price": "bid",
    "top_ask_price": "ask",
    "top_bid_quantity": "bid_qty",
    "top_ask_quantity": "ask_qty",
    "oi": "oi",
    "previous_oi": "oi_prev",
    "volume": "volume",
    "implied_volatility": "iv",
}
# Dhan writes "absent" as 0 for prices; for OI / volume 0 is a real reading.
_ZERO_IS_ABSENT = {"ltp", "prev_close", "bid", "ask", "iv"}
# Fields the WebSocket may refresh between chain polls.
_WS_FIELDS = {"ltp", "volume", "oi", "bid", "ask", "bid_qty", "ask_qty", "prev_close", "oi_prev"}
_LEG_FIELDS = ("ltp", "prev_close", "oi", "oi_prev", "bid", "ask", "bid_qty", "ask_qty", "volume", "iv", "delta")


def now_ist() -> datetime:
    return datetime.now(IST)


def market_open(t: datetime) -> bool:
    return t.weekday() < 5 and OPEN <= t.time() <= CLOSE


class Engine:
    def __init__(self, settings: Settings | None = None) -> None:
        self.s = settings or Settings.from_env()
        self.cfg = load_params(self.s)
        self._cid, self._tok = load_credentials(self.s)
        self.step = float(self.cfg["indices"][self.s.underlying].get("strike_step", 50))
        self.vix_sid = str(self.cfg.get("data", {}).get("vix_security_id", self.s.vix_security_id))
        self.index_sid = str(self.s.underlying_scrip)

        # live store -- mutated only on the engine loop
        self._legs: dict[tuple[float, str], dict[str, tuple[Any, float]]] = {}
        self._sid: dict[str, tuple[float, str]] = {}
        self._spot: tuple[float, float] | None = None  # (value, monotonic ts)
        self._vix: tuple[float, float] | None = None
        self._bars: dict[str, tuple[Bar, ...]] = {}
        self._bars_atm: float | None = None
        self.expiry: date | None = None
        self.baseline: DayBaseline | None = None
        self.day = now_ist().date()
        self.history: History | None = None
        self._atm_changed = asyncio.Event()

        # read by the UI thread
        self.latest: dict[str, Any] | None = None
        self.latest_card: dict[str, Any] | None = None
        self.status: dict[str, Any] = {"started_at": now_ist().isoformat(), "errors": {}}
        self._series: deque[dict[str, Any]] = deque(maxlen=8000)
        self._tape: deque[dict[str, Any]] = deque(maxlen=60)
        self._tick_times: deque[float] = deque(maxlen=5000)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._last_key: tuple[Any, ...] | None = None
        self._last_persist = 0.0
        self.transitions: deque[dict[str, Any]] = deque(maxlen=500)
        self.paper_cfg = self._paper_config() if self.s.paper else None
        self.paper: PaperBook | None = None
        self.next_paper_scan: datetime | None = None
        # OBD (F-126): a separate PAPER engine. Its own params file and stamp;
        # absent file -> engine off. It rides the paper scan's refreshed bars.
        obd_yaml = REPO_DIR / "config" / "obd.yaml"
        self.obd_params = obd.load_params(obd_yaml) if self.s.paper and obd_yaml.exists() else None
        self.obd: ObdBook | None = None
        self.obd_halted: str | None = None

    # -- thread entry ----------------------------------------------------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=lambda: asyncio.run(self._main()), name="monitor-engine", daemon=True)
        self._thread.start()

    @property
    def alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def series(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._series)

    def tape(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._tape)

    def ticks_per_sec(self, window: float = 5.0) -> float:
        cut = _time.monotonic() - window
        with self._lock:
            return sum(1 for t in self._tick_times if t >= cut) / window

    # -- main ------------------------------------------------------------

    async def _main(self) -> None:
        refresh = lambda: load_credentials(self.s)  # noqa: E731 -- token rotates under us
        self.rest = DhanRest(self._cid, self._tok, refresh=refresh)
        self.feed = DhanFeed(self._cid, self._tok, refresh=refresh)
        self._atm_changed = asyncio.Event()
        self._roll_day(self.day)
        await asyncio.gather(
            self._supervise("chain", self._chain_loop),
            self._supervise("feed", self._feed_loop),
            self._supervise("candles", self._candle_loop),
            self._supervise("baseline", self._baseline_loop),
            self._supervise("score", self._score_loop),
            self._supervise("day", self._day_loop),
            self._supervise("paper", self._paper_loop),
        )

    async def _supervise(self, name: str, fn: Any) -> None:
        while True:
            try:
                await fn()
                return
            except Exception as exc:  # a monitor task must never die silently: record + restart
                self.status["errors"][name] = f"{now_ist():%H:%M:%S} {type(exc).__name__}: {exc}"[:300]
                await asyncio.sleep(3)

    def _roll_day(self, day: date) -> None:
        self.day = day
        self.status["purged"] = purge_other_days(self.s.data_dir, day)
        if self.history:
            self.history.close()
        self.history = History(db_path(self.s.data_dir, day))
        self.baseline = load_baseline(baseline_path(self.s.data_dir, day))
        self._series.clear()
        self.transitions.clear()
        self._last_key = None
        if self.paper is not None:
            self.paper.close()
            self.paper = None
        if self.paper_cfg is not None:
            self.paper = PaperBook(self.paper_cfg, self.s.paper_log_dir, day, now=now_ist)
        self.next_paper_scan = None
        if self.obd is not None:
            self.obd.close()
            self.obd = None
        if self.obd_params is not None and self.obd_halted is None:
            self.obd = ObdBook(self.obd_params, self.s.paper_log_dir, self.s.underlying,
                               int(self.cfg["indices"][self.s.underlying]["lot_size"]), day,
                               quotes=self._obd_quote, spot=lambda: self._spot[0] if self._spot else None)

    async def _day_loop(self) -> None:
        while True:
            await asyncio.sleep(20)
            today = now_ist().date()
            if today != self.day:
                self._roll_day(today)

    # -- chain -----------------------------------------------------------

    async def _chain_loop(self) -> None:
        while True:
            if self.expiry is None or self.expiry < now_ist().date():
                exps = await self.rest.expiries(self.s.underlying_scrip)
                today = now_ist().date()
                self.expiry = next((d for d in exps if d >= today), None)
                if self.expiry is None:
                    raise DhanError("no current expiry returned")
                self._legs.clear()
                self._sid.clear()
            t_req = _time.monotonic()
            data = await self.rest.chain(self.s.underlying_scrip, self.expiry)
            self._ingest_chain(data, t_req)
            self.status["last_chain_at"] = now_ist().isoformat()
            self.status["errors"].pop("chain", None)
            await self._update_subscription()
            await asyncio.sleep(0.5 if market_open(now_ist()) else 10)

    def _ingest_chain(self, data: dict[str, Any], t: float) -> None:
        """`t` is when the request was SENT: anything the WebSocket delivered
        after that is fresher than this payload and is kept."""
        spot = data.get("last_price")
        if spot and (self._spot is None or self._spot[1] < t):
            self._spot = (float(spot), t)
        for k, node in data["oc"].items():
            strike = float(k)
            for dside, side in (("ce", "CE"), ("pe", "PE")):
                leg = node.get(dside) if isinstance(node, dict) else None
                if not leg:
                    continue
                store = self._legs.setdefault((strike, side), {})
                for dk, f in _CHAIN_KEYS.items():
                    v = leg.get(dk)
                    if v is None or (f in _ZERO_IS_ABSENT and v == 0):
                        v = None
                    # Never let a REST poll overwrite a fresher WS value.
                    if f in _WS_FIELDS and f in store and store[f][1] > t:
                        continue
                    store[f] = (None if v is None else float(v), t)
                g = leg.get("greeks") or {}
                store["delta"] = (None if g.get("delta") is None else float(g["delta"]), t)
                sid = leg.get("security_id")
                if sid:
                    store["security_id"] = (str(sid), t)
                    self._sid[str(sid)] = (strike, side)

    def _atm(self, spot: float) -> float | None:
        strikes = sorted({k for (k, _s), f in self._legs.items() if f.get("ltp", (None,))[0]})
        return min(strikes, key=lambda k: (abs(k - spot), k)) if strikes else None

    async def _update_subscription(self) -> None:
        if self._spot is None:
            return
        atm = self._atm(self._spot[0])
        if atm is None:
            return
        if atm != self._bars_atm:
            self._atm_changed.set()
        w = self.s.ws_strike_width * self.step
        want = {("IDX_I", self.index_sid), ("IDX_I", self.vix_sid)}
        for (k, _side), f in self._legs.items():
            sid = f.get("security_id", (None,))[0]
            if sid and abs(k - atm) <= w + 1e-6:
                want.add(("NSE_FNO", sid))
        if self.paper is not None and self.paper.ladder.is_open():
            want.add(("NSE_FNO", self.paper.ladder.security_id))  # never lose the held leg
        if self.obd is not None:  # nor OBD's (traded, shadow and baseline legs)
            for key in self.obd.held_legs():
                sid = self._legs.get(key, {}).get("security_id", (None,))[0]
                if sid:
                    want.add(("NSE_FNO", sid))
        await self.feed.want(want)
        self.status["subscribed"] = len(self.feed._wanted)

    # -- feed ------------------------------------------------------------

    async def _feed_loop(self) -> None:
        while self._spot is None:  # need the chain first, for security ids
            await asyncio.sleep(0.5)
        async for tick in self.feed.ticks():
            self._on_tick(tick)

    def _on_tick(self, tick: Tick) -> None:
        t = _time.monotonic()
        f = tick.fields
        label = tick.security_id
        if tick.segment == SEG_IDX:
            ltp = f.get("ltp")
            if ltp and ltp > 0:
                if tick.security_id == self.index_sid:
                    self._spot, label = (float(ltp), t), self.s.underlying
                elif tick.security_id == self.vix_sid:
                    self._vix, label = (float(ltp), t), "INDIA VIX"
        elif tick.segment == SEG_FNO and tick.security_id in self._sid:
            key = self._sid[tick.security_id]
            store = self._legs.setdefault(key, {})
            for name, v in f.items():
                if name not in _WS_FIELDS:
                    continue
                if name in _ZERO_IS_ABSENT and not v:
                    continue  # a zero price is not a price
                store[name] = (float(v), t)
            label = f"{int(key[0])} {key[1]}"
            ltp = f.get("ltp")
            if self.paper is not None and ltp and ltp > 0:
                self.paper.on_tick(tick.security_id, now_ist(), float(ltp))
            if self.obd is not None and key in self.obd.held_legs():
                self._obd_call(lambda: self.obd.on_tick(key[0], key[1], now_ist()))  # type: ignore[union-attr]
        else:
            return
        with self._lock:
            self._tick_times.append(t)
            if "ltp" in f:
                self._tape.appendleft({
                    "time": now_ist().strftime("%H:%M:%S.%f")[:-3],
                    "instrument": label,
                    "ltp": round(float(f["ltp"]), 2),
                    "volume": f.get("volume"),
                    "oi": f.get("oi"),
                    "bid": f.get("bid"),
                    "ask": f.get("ask"),
                })
        self.status["last_tick_at"] = now_ist().isoformat()
        self.status["feed_connected"] = self.feed.connected

    # -- candles ---------------------------------------------------------

    async def _candle_loop(self) -> None:
        while self._spot is None:
            await asyncio.sleep(0.5)
        while True:
            await self._refresh_bars()
            self._atm_changed.clear()
            with contextlib.suppress(TimeoutError):  # timeout = routine refresh
                await asyncio.wait_for(self._atm_changed.wait(), timeout=self.s.candle_every_s)

    async def _refresh_bars(self) -> None:
        assert self._spot is not None
        atm = self._atm(self._spot[0])
        today = now_ist().date()
        jobs: dict[str, Any] = {
            "index": self.rest.intraday(self.index_sid, "IDX_I", "INDEX", today),
            "vix": self.rest.intraday(self.vix_sid, "IDX_I", "INDEX", today),
        }
        if atm is not None:
            for side in ("CE", "PE"):
                sid = self._legs.get((atm, side), {}).get("security_id", (None,))[0]
                if sid:
                    jobs[side] = self.rest.intraday(sid, "NSE_FNO", "OPTIDX", today)
        results = await asyncio.gather(*jobs.values(), return_exceptions=True)
        bars: dict[str, tuple[Bar, ...]] = {}
        for name, res in zip(jobs, results, strict=True):
            if isinstance(res, BaseException):
                self.status["errors"][f"candles:{name}"] = f"{now_ist():%H:%M:%S} {res}"[:300]
                continue
            self.status["errors"].pop(f"candles:{name}", None)
            bars[name] = tuple(Bar(b["o"], b["h"], b["l"], b["c"], b["v"], b["ts_close"]) for b in res)
        if bars.get("vix"):
            last = bars["vix"][-1].c
            if self._vix is None or self._vix[1] < _time.monotonic() - 30:
                self._vix = (last, _time.monotonic())
        self._bars = {**{k: v for k, v in self._bars.items() if atm == self._bars_atm}, **bars}
        self._bars_atm = atm
        self.status["last_candles_at"] = now_ist().isoformat()

    # -- baseline --------------------------------------------------------

    async def _baseline_loop(self) -> None:
        while True:
            if self.baseline is None or self.baseline.trade_date != self.day:
                t = now_ist()
                if self.s.baseline_source == "framework":
                    b = load_baseline(REPO_DIR / "state" / f"session_{self.day:%Y%m%d}.json")
                    if b is not None:
                        self.baseline = b
                elif t.time() >= OPEN or t.weekday() >= 5:
                    await self._capture_baseline()
            await asyncio.sleep(15)

    async def _capture_baseline(self) -> None:
        while self._spot is None or self.expiry is None:
            await asyncio.sleep(0.5)
        today = self.day
        idx_daily, vix_daily, vix_5m = await asyncio.gather(
            self.rest.daily(self.index_sid, "IDX_I", "INDEX", today - timedelta(days=60), today),
            self.rest.daily(self.vix_sid, "IDX_I", "INDEX", today - timedelta(days=20), today),
            self.rest.intraday(self.vix_sid, "IDX_I", "INDEX", today),
            return_exceptions=True,
        )
        if isinstance(idx_daily, BaseException):
            raise DhanError(f"index daily history unavailable: {idx_daily}")
        vd = [] if isinstance(vix_daily, BaseException) else vix_daily
        v5 = [] if isinstance(vix_5m, BaseException) else vix_5m
        prior = [b for b in idx_daily if b["ts_open"].date() < today]
        vix_now = v5[-1]["c"] if v5 else (vd[-1]["c"] if vd else None)
        # Same convention as the strategy's capture: prior VIX = 2nd-last daily bar.
        vix_prev = vd[-2]["c"] if len(vd) >= 2 else vix_now
        spot = self._spot[0]
        atm = self._atm(spot)
        ivs = {s: self._legs.get((atm, s), {}).get("iv", (None,))[0] for s in ("CE", "PE")} if atm else {}
        y = prior[-1] if prior else None
        regime = None
        if vix_now is not None and vix_prev is not None:
            broke = bool(y) and (spot > y["h"] or spot < y["l"])
            regime = scoring.classify_regime(0.0, vix_now, vix_prev, broke, self.cfg)
        captured = now_ist()
        b = DayBaseline(
            trade_date=today,
            captured_at=captured,
            iv_base_ce=ivs.get("CE"),
            iv_base_pe=ivs.get("PE"),
            vix_base=vix_now,
            vix_prev=vix_prev,
            hv30=scoring.hv30(tuple(x["c"] for x in prior)),
            y_high=y["h"] if y else None,
            y_low=y["l"] if y else None,
            y_close=y["c"] if y else None,
            regime=regime,
            base_late=captured.time() > BASE_LATE_AFTER,
        )
        save_baseline(baseline_path(self.s.data_dir, today), b)
        self.baseline = b

    # -- scoring ---------------------------------------------------------

    def _leg(self, key: tuple[float, str]) -> Leg | None:
        f = self._legs.get(key)
        if not f or not f.get("ltp", (None,))[0]:
            return None
        vals = {n: f.get(n, (None,))[0] for n in _LEG_FIELDS}
        missing = tuple(n for n, v in vals.items() if v is None)
        return Leg(**{n: (0.0 if v is None else float(v)) for n, v in vals.items()},
                   security_id=f.get("security_id", ("",))[0] or "", missing=missing)

    def build_view(self) -> MarketView | None:
        if self._spot is None:
            return None
        spot = self._spot[0]
        atm = self._atm(spot)
        if atm is None:
            return None
        chain: dict[float, dict[str, Leg]] = {}
        for key in self._legs:
            leg = self._leg(key)
            if leg is not None:
                chain.setdefault(key[0], {})[key[1]] = leg
        now = now_ist()
        same_atm = atm == self._bars_atm
        return MarketView(
            index=self.s.underlying,
            now=now,
            spot=spot,
            chain=chain,
            atm=atm,
            step=self.step,
            dte=(self.expiry - now.date()).days if self.expiry else 0,
            vix=self._vix[0] if self._vix else 0.0,
            baseline=self.baseline,
            index_bars=self._bars.get("index", ()),
            leg_bars={s: self._bars[s] for s in ("CE", "PE") if same_atm and s in self._bars},
            expiry=self.expiry,
        )

    async def _score_loop(self) -> None:
        started = _time.monotonic()
        while True:
            await asyncio.sleep(self.s.score_every_s)
            # Warm-up: don't publish a verdict before the first candle fetch has
            # landed, or it is scored on a zero VIX and no candles. After 20 s
            # score anyway -- the row then names what is missing.
            waited = _time.monotonic() - started
            baseline_due = self.baseline is None and (now_ist().time() >= OPEN or now_ist().weekday() >= 5)
            if ("last_candles_at" not in self.status and waited < 20) or (baseline_due and waited < 60):
                self.status["warming_up"] = True
                continue
            self.status["warming_up"] = False
            view = self.build_view()
            if view is None:
                continue
            t0 = _time.perf_counter()
            card = await scoring.evaluate_async(view, self.cfg)
            self.status["eval_ms"] = round((_time.perf_counter() - t0) * 1000, 2)
            row = flatten(card, view, self.cfg)
            key = (row["decision"], row["chosen"], row["tier"], row["verdict"])
            changed = self._last_key is not None and key != self._last_key
            if changed:
                prev = self._last_key
                self.transitions.appendleft({
                    "time": row["time"], "from": f"{prev[0]} {prev[1] or ''}".strip(),
                    "to": f"{row['decision']} {row['chosen'] or ''}".strip(),
                    "adj_ce": row.get("ce_adj"), "adj_pe": row.get("pe_adj"), "why": row.get("reasons"),
                })
            self._last_key = key
            self.latest_card, self.latest = card, row
            with self._lock:
                self._series.append(row)
            mono = _time.monotonic()
            if self.history and (changed or mono - self._last_persist >= self.s.history_every_s):
                self.history.append(row, changed=changed)
                self._last_persist = mono
            self.status["feed_connected"] = self.feed.connected
            self.status["feed_reconnects"] = self.feed.reconnects
            self.status["feed_error"] = self.feed.last_error
            self.status["spot_age_s"] = round(_time.monotonic() - self._spot[1], 1) if self._spot else None
            self.status["vix_age_s"] = round(_time.monotonic() - self._vix[1], 1) if self._vix else None

    # -- paper -----------------------------------------------------------

    def _paper_config(self) -> PaperConfig:
        lad = self.cfg.get("ladder") or {}
        # F-123 blocks: absent -> the pre-F-123 behaviour (PaperConfig defaults).
        avg = lad.get("averaging") or {}
        cs = lad.get("cs_window") or {}
        guard = lad.get("feed_guard") or {}
        return PaperConfig(
            lots=self.s.paper_lots or int(lad.get("lots", 10)),
            lot_size=int(self.cfg["indices"][self.s.underlying]["lot_size"]),
            target_pts=self.s.paper_target_pts,
            stop_pts=self.s.paper_stop_pts,
            max_adds=self.s.paper_max_adds,
            strike_selection=str(lad.get("strike_selection", "atm")),
            last_entry=self.s.paper_last_entry,
            eod_flat=self.s.paper_eod_flat,
            entry_gate=str(lad.get("entry_gate", "enter")),
            averaging=str(avg.get("mode", "always")),
            avg_min_secs=float(avg.get("min_secs", 60.0)),
            avg_tiers=tuple(avg.get("tiers", ("T1",))),
            cs_min=None if cs.get("min") is None else int(cs["min"]),
            cs_max=None if cs.get("max") is None else int(cs["max"]),
            max_spot_age_s=None if guard.get("max_spot_age_s") is None else float(guard["max_spot_age_s"]),
            refuse_input_gaps=bool(guard.get("refuse_input_gaps", False)),
            max_frozen_scans=None if guard.get("max_frozen_scans") is None else int(guard["max_frozen_scans"]),
            charges=None if not lad.get("charges") else {k: float(v) for k, v in lad["charges"].items()},
            # Stated or absent -- never defaulted here; absent keeps PaperConfig's 0.0.
            **({"slippage_pts": float(lad["slippage_pts"])} if "slippage_pts" in lad else {}),
        )

    async def _paper_loop(self) -> None:
        assert self.paper_cfg is not None or not self.s.paper
        if self.paper_cfg is None:
            return
        while True:
            book, now = self.paper, now_ist()
            if self.obd is not None:
                self._obd_call(lambda: self.obd.on_timer(now))  # type: ignore[union-attr]
            if book is not None:
                if self._spot is not None:
                    book.on_feed(self.feed.connected)
                if self.next_paper_scan is None or self.next_paper_scan.date() != now.date():
                    self.next_paper_scan = next_scan(now, self.paper_cfg)
                slot = self.next_paper_scan
                if slot is not None and now >= slot:
                    self.next_paper_scan = next_scan(slot, self.paper_cfg)
                    await self._paper_scan(book, slot)
                if not book.flattened and now.weekday() < 5 and now.time() >= self.paper_cfg.eod_flat:
                    book.eod()
            await asyncio.sleep(0.2)

    async def _paper_scan(self, book: PaperBook, slot: datetime) -> None:
        """Score once at the slot -- with the 5m bars refetched first so the bar
        that just closed is in hand -- and hand the card to the book."""
        t0 = _time.perf_counter()
        bars_ok = True
        if self._spot is not None:
            try:
                await asyncio.wait_for(self._refresh_bars(), timeout=4)
            except Exception as exc:  # stale bars are scored and named, never hidden
                bars_ok = False
                book.run.write("scan bar refresh failed", level="warning", slot=f"{slot:%H:%M}", detail=str(exc)[:200])
        view = self.build_view()
        if view is None:
            book.run.write("scan skipped: no market view yet", level="warning", slot=f"{slot:%H:%M}")
            return
        card = await scoring.evaluate_async(view, self.cfg)
        last_bar = scoring.only_closed(view.index_bars)[-1:] if view.index_bars else ()
        last_close = last_bar[0].ts if last_bar else None
        timing = {
            "scheduled": slot.isoformat(),
            "duration_ms": round((_time.perf_counter() - t0) * 1000, 1),
            "bars_refreshed": bars_ok,
            "last_closed_index_bar": last_close.isoformat() if last_close else None,
            "bar_race": None if last_close is None else last_close < slot,
            "inputs_missing": flatten(card, view, self.cfg)["inputs_missing"],
            # F-122 / F-123: what the paper book's entry gate checks.
            "input_gaps": scoring.input_gaps(view),
            "spot_age_s": round(_time.monotonic() - self._spot[1], 1) if self._spot else None,
        }
        book.on_scan(slot, card, view.chain, self.step, timing)
        if self.obd is not None and self.obd.in_window(slot):
            self._obd_call(lambda: self.obd.on_scan(slot, card, view))  # type: ignore[union-attr]

    def _obd_quote(self, strike: float, side: str) -> Quote | None:
        """Top of book for one leg from the live store (WebSocket full packet /
        REST chain). Age = seconds since the bid/ask were received; None if
        either is absent -- never a guessed price."""
        f = self._legs.get((strike, side))
        if not f or "bid" not in f or "ask" not in f:
            return None
        sid = f.get("security_id", (None,))[0]
        if not sid:
            return None
        (bid, tb), (ask, ta) = f["bid"], f["ask"]
        if bid is None or ask is None:  # the chain stores an absent side of the book as None
            return None
        val = lambda k: f[k][0] if k in f else None  # noqa: E731
        return Quote(security_id=str(sid), bid=float(bid), ask=float(ask), ltp=val("ltp"), bid_qty=val("bid_qty"),
                     ask_qty=val("ask_qty"), age_s=round(_time.monotonic() - min(tb, ta), 2),
                     recv=max(tb, ta, f["ask_qty"][1] if "ask_qty" in f else ta))

    def _obd_call(self, fn: Any) -> None:
        """OBD must never disturb IOF (F-126): a failure HALTS the OBD engine for
        the rest of the process -- recorded, not swallowed -- and IOF carries on."""
        try:
            fn()
        except Exception as exc:  # isolation boundary: halt OBD, never the IOF scan
            self.obd_halted = f"{now_ist():%H:%M:%S} {type(exc).__name__}: {exc}"[:300]
            self.status["errors"]["obd"] = f"OBD HALTED {self.obd_halted}"
            if self.obd is not None:
                self.obd.close()
            self.obd = None


_shared: Engine | None = None
_shared_lock = threading.Lock()


def shared() -> Engine:
    """The one engine per process, started on first call. `serve.py` calls it
    at boot so scans and the paper book run with no browser connected; the UI
    calls it to get the same instance."""
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = Engine()
            _shared.start()
        return _shared


def flatten(card: dict[str, Any], view: MarketView, cfg: dict[str, Any]) -> dict[str, Any]:
    """One evaluation as a flat row: every input, every score, the verdict."""
    ts = datetime.fromisoformat(card["ts"])
    at = card.get("at") or {}
    tg = card.get("targets") or {}
    row: dict[str, Any] = {
        "ts": card["ts"],
        "time": ts.strftime("%H:%M:%S"),
        "decision": card["decision"],
        "verdict": card["verdict"],
        "live": card["live"],
        "lots": card["lots"],
        "chosen": card.get("chosen"),
        "tier": card.get("tier"),
        "regime": card.get("regime"),
        "regime_shadow": card.get("regime_shadow"),
        "spot": round(view.spot, 2),
        "vix": round(view.vix, 2),
        "atm": view.atm,
        "dte": view.dte,
        "pcr": card.get("pcr"),
        "max_pain": card.get("max_pain"),
        "avg_iv_chg": card.get("avg_iv_chg"),
        "vix_chg": card.get("vix_chg"),
        "spread": card.get("spread"),
        "spread_rule_fired": card.get("spread_rule_fired", False),
        "weighted_adj": card.get("weighted_adj"),
        "shadow_verdict": card.get("shadow_verdict"),
        "live_min": card.get("live_min"),
        "anti_traps": "+".join(k for k, v in at.items() if v),
        "at7_dislocation_pct": card.get("at7_dislocation_pct"),
        "risk_flags": ",".join(card.get("risk_flags", [])),
        "flags": ",".join(card.get("flags", [])),
        "dq_flags": ",".join(card.get("dq_flags", [])),
        "gate": card.get("gate"),
        "reasons": "; ".join(card.get("reasons", [])),
        "entry_ref": card.get("entry_ref"),
        "t1": tg.get("t1"), "t2": tg.get("t2"), "t3": tg.get("t3"), "sl": tg.get("sl"),
        "target_method": tg.get("method"),
        "inputs_missing": ",".join(m for m, gone in (
            ("vix", view.vix <= 0),
            ("baseline", view.baseline is None),
            ("index_5m", not view.index_bars),
            ("ce_5m", not view.leg_bars.get("CE")),
            ("pe_5m", not view.leg_bars.get("PE")),
        ) if gone),
    }
    sides: dict[str, scoring.SideResult] = card.get("sides") or {}
    for side in ("CE", "PE"):
        p = side.lower()
        leg = view.chain.get(view.atm, {}).get(side)
        if leg is not None:
            row.update({
                f"{p}_ltp": leg.ltp,
                f"{p}_ltp_chg": round(leg.ltp_chg_pct, 2),
                f"{p}_oi": leg.oi,
                f"{p}_oi_prev": leg.oi_prev,
                f"{p}_volume": leg.volume,
                f"{p}_iv": leg.iv,
                f"{p}_delta": leg.delta,
                f"{p}_bid": leg.bid,
                f"{p}_ask": leg.ask,
                f"{p}_missing": ",".join(leg.missing),
            })
        r = sides.get(side)
        if r is None:
            continue
        row.update({
            f"{p}_adj": r.adj,
            f"{p}_raw": r.raw,
            f"{p}_disc": r.discount,
            f"{p}_vetoes": ",".join(r.vetoes),
            f"{p}_iv_chg": r.iv_chg,
            f"{p}_vv": r.vol_velocity,
            f"{p}_oi_chg": round(scoring.oi_change_pct(r.leg.oi, r.leg.oi_prev, cfg["oi_guard"]), 2),
        })
        for k, d in r.dims.items():
            row[f"{p}_{k}"] = d.score
            row[f"{p}_{k}_note"] = d.note
    return row
