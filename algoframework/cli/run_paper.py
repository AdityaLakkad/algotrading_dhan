"""`python -m algoframework.cli.run_paper` -- run a strategy against live data.

PLAN.md Phase 5 acceptance: "Full paper session 09:15-15:30, unattended, zero
manual intervention."

Wires the whole framework together:

    preflight -> config -> scrip master -> capability check -> session loop

**It cannot place a real order.** `PaperBroker` reports
`places_real_orders=False`, and `OrderManager` refuses to construct if a broker
that CAN place real orders is handed to a disarmed manager. Arming requires all
three gates and a separate runner (PLAN.md Phase 4).
"""

from __future__ import annotations

import argparse
import sys
import time as wallclock
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from algoframework.core.capability import check
from algoframework.core.clock import Clock, RealClock, to_ist
from algoframework.core.config import load_config
from algoframework.core.contracts import (
    Candle,
    Decision,
    MarketMode,
    Snapshot,
    SourceCapabilities,
)
from algoframework.core.errors import AlgoFrameworkError, DataError
from algoframework.core.modes import Mode
from algoframework.core.registry import REGISTRY
from algoframework.core.secrets import load_env_file, resolve_secret
from algoframework.data.feed_process import FeedProcess
from algoframework.data.scripmaster import ScripMaster
from algoframework.data.sources.dhan_rest import DhanRestSource
from algoframework.data.sources.dhan_ws_protocol import REQUEST_SUBSCRIBE_TICKER
from algoframework.execution.broker.paper import PaperBroker
from algoframework.execution.ops_limiter import OpsLimiter
from algoframework.execution.order_manager import OrderManager
from algoframework.execution.paper_ladder import (
    LadderConfig,
    LadderCsvWriter,
    LadderEvent,
    PaperLadderRunner,
)
from algoframework.execution.tick_ladder import TickLadderBook, TickPump
from algoframework.features.availability import with_derived
from algoframework.features.rolling import RollingMeans
from algoframework.features.session import SessionBaselines, capture_once
from algoframework.features.standard import build_engine, inputs_for
from algoframework.observability.alerts import Alerter
from algoframework.observability.both_sides_csv import BothSidesCsvWriter
from algoframework.observability.logging import configure, get_logger
from algoframework.observability.metrics import Metrics
from algoframework.observability.signal_csv import SignalCsvWriter
from algoframework.persistence.decision_log import DecisionLog
from algoframework.persistence.execution_log import ExecutionLog
from algoframework.persistence.migrations_runner import connect
from algoframework.risk import capital as cap
from algoframework.risk.overlay import OverlayState
from algoframework.runtime.heartbeat import Heartbeat
from algoframework.runtime.session import ExecutionRecord, Session, SessionSchedule
from algoframework.strategies.base import SessionContext
from algoframework.strategies.example.strategy import build as build_example
from algoframework.strategies.iof.feat import hv30 as iof_hv30
from algoframework.strategies.iof.params import require_iof_config
from algoframework.strategies.iof.regime import classify as iof_classify
from algoframework.strategies.iof.strategy import build as build_iof
from algoframework.strategies.sma_crossover.strategy import build as build_sma_crossover

ROOT = Path(__file__).resolve().parents[2]
NIFTY_SCRIP = 13
log = get_logger("run_paper")


def log_ladder_event(ev: LadderEvent, *, book: str = "5m") -> None:
    """One structured line per ladder event.

    The kind goes out as ``ladder_event``, not ``event``: structlog's first
    positional argument IS ``event``, so ``event=`` raises TypeError -- which
    killed the 2026-09-29 session on the ladder's first ENTRY.
    """
    log.info(
        "paper ladder",
        book=book,
        ladder_event=ev.event,
        side=ev.side,
        strike=ev.strike,
        price=ev.price,
        total_lots=ev.total_lots,
        avg_entry=ev.avg_entry,
        target=ev.target,
        stop=ev.stop,
        adds_used=ev.adds_used,
        pnl_rupees=ev.pnl_rupees,
        note=ev.note,
    )


def snapshots_from_rest(
    source: DhanRestSource,
    *,
    underlying: str,
    expiry: date,
    clock: RealClock,
    caps: SourceCapabilities,
    interval_seconds: float,
    max_iterations: int,
    align_every: timedelta | None = None,
    sleep: Callable[[float], None] = wallclock.sleep,
) -> Iterator[tuple[Snapshot, OverlayState, Mapping[tuple[float, str], Any], datetime | None]]:
    """Poll the chain and yield snapshots (with the parallel broker-greeks map).

    Respects the 3s chain throttle by asking it how long to wait rather than
    guessing. The WS feed is the lower-latency path; REST polling is what makes
    an unattended paper session possible without a socket process.

    ``align_every`` pins each poll to the wall-clock grid (09:20:00, 09:25:00,
    ...) instead of sleeping a fixed interval after the previous scan, which
    drifted by the scan's own duration every window (09:16:08 -> 09:20:48 ->
    ... on 2026-09-30). The 4th element yielded is the boundary the poll was
    scheduled for (``None`` when not aligned). A scan that runs past the next
    boundary skips it -- never two scans back to back -- and says so.
    """
    scheduled: datetime | None = None
    for _ in range(max_iterations):
        if align_every is not None:
            now = clock.now()
            if scheduled is not None and now >= scheduled + align_every:
                log.warning(
                    "scan overran boundary",
                    scheduled=scheduled.isoformat(),
                    finished=now.isoformat(),
                    boundaries_skipped=int((now - scheduled) / align_every),
                )
            scheduled = next_scan_boundary(now, align_every)
            # Re-check after waking: a sleep can return a hair early.
            while (remaining := (scheduled - clock.now()).total_seconds()) > 0:
                sleep(remaining)
        wait = source.chain_throttle.time_until_ready().total_seconds()
        if wait > 0:
            wallclock.sleep(wait + 0.05)

        chain = source.chain(NIFTY_SCRIP, expiry, underlying=underlying)
        now = clock.now()
        age = (now - chain.ts_receive).total_seconds()
        mode = MarketMode.STALE if age > 300 else MarketMode.NORMAL

        yield (
            Snapshot(
                underlying=underlying,
                spot=chain.spot,
                vix=None,
                chain=chain.quotes,
                candles={},
                market_mode=mode,
                ts=now,
                source_caps=SourceCapabilities(
                    name=source.name,
                    granularity=timedelta(seconds=3),
                    fields=dict(caps.fields),
                ),
            ),
            OverlayState(),
            chain.greeks,
            scheduled,
        )
        if align_every is None and interval_seconds > 0:
            sleep(interval_seconds)


def next_scan_boundary(now: datetime, every: timedelta) -> datetime:
    """The first multiple of ``every`` since IST midnight strictly after ``now``.

    Strictly after, so a scan that finishes exactly on a boundary waits for the
    next one rather than scanning twice in the same window.
    """
    if every <= timedelta(0):
        raise ValueError(f"scan interval must be positive, got {every!r}")
    ist = to_ist(now)
    midnight = ist.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight + every * (int((ist - midnight) / every) + 1)


def bar_race(candles: Sequence[Candle], scheduled: datetime) -> bool | None:
    """Did this aligned scan catch Dhan before it opened the new 5m bar?

    IOF always drops the last candle as the forming one (`iof/feat.closed`).
    At a boundary the last candle should be the bar opening AT that boundary.
    If it is the bar that just closed, Dhan had not rolled over yet, and the
    engine dropped a real closed bar -- that scan ran one bar behind.
    ``None`` when there is nothing to judge from.
    """
    if not candles:
        return None
    return to_ist(candles[-1].ts_open) < to_ist(scheduled)


def _log_scan_timing(snap: Snapshot, scheduled: datetime, finished: datetime) -> None:
    """One line per aligned scan: how late it started, how long it took, and
    whether Dhan had rolled over to the new 5m bar when it was read (F-119)."""
    race = bar_race(snap.candles.get("5m") or (), scheduled)
    (log.warning if race else log.info)(
        "scan timing",
        scheduled=scheduled.isoformat(),
        chain_ready_ms=round((snap.ts - scheduled).total_seconds() * 1000),
        duration_ms=round((finished - scheduled).total_seconds() * 1000),
        bar_race=race,
    )


def _parse_params(raw: list[str]) -> dict[str, Any]:
    """`["k=1", "flag=true", "name=x"]` -> `{"k": 1, "flag": True, "name": "x"}`.

    Typed so a strategy reading `ctx.params["base_lots"]` gets an int, not "1".
    Order of attempts: int, float, bool, then the string as-is.
    """
    out: dict[str, Any] = {}
    for item in raw:
        if "=" not in item:
            raise SystemExit(f"--param must be KEY=VALUE, got {item!r}")
        key, value = item.split("=", 1)
        key = key.strip()
        text = value.strip()
        parsed: object
        try:
            parsed = int(text)
        except ValueError:
            try:
                parsed = float(text)
            except ValueError:
                lowered = text.lower()
                parsed = lowered == "true" if lowered in ("true", "false") else text
        out[key] = parsed
    return out


def tick_subscription(
    chain: Mapping[tuple[float, str], Any], spot: float, *, width: int
) -> tuple[tuple[str, str], ...]:
    """CE and PE legs within `width` strikes of ATM, as feed subscription pairs.

    The tick ladder's feed is subscribed once, at the first scan, so it must
    cover every leg the ladder might buy as spot moves through the day. A leg
    outside it is REFUSED by the book, never priced from somewhere else.
    """
    atm = _nearest_strike(chain, spot)
    if atm is None:
        return ()
    strikes = sorted({k for k, _ in chain})
    i = strikes.index(atm)
    near = set(strikes[max(0, i - width) : i + width + 1])
    return tuple(
        ("NSE_FNO", str(q.security_id))
        for (strike, _side), q in sorted(chain.items())
        if strike in near and q.security_id
    )


def _nearest_strike(chain: Mapping[tuple[float, str], Any], spot: float) -> float | None:
    """ATM = strike nearest spot, ties to the lower strike (features/chain.py).

    Recomputed here so the option-leg candle keys (`opt:<atm>:CE/PE`) match the
    `atm_strike` feature the IOF strategy keys its lookups on.
    """
    strikes = sorted({k for k, _ in chain})
    if not strikes:
        return None
    return min(strikes, key=lambda k: (abs(k - spot), k))


def _capture_iof_baseline(
    source: DhanRestSource,
    index_sid: str,
    iof_params: Mapping[str, Any],
    *,
    underlying: str,
    expiry: date,
    clock: Clock,
    state_dir: Path,
) -> SessionBaselines:
    """Capture IOF's locked session baseline -- once per day, then reloaded.

    Mirrors `iof_v2/iof/scan/live.py::capture` + `scan/session.load_or_capture`:
    ATM broker IV at the open, yesterday's H/L/C, hv30 of daily closes ending
    yesterday, VIX now / prior close, and the regime classified ONCE via the
    ported classifier. `capture_once` persists it to
    `state/session_<date>.json`, so a restart reloads rather than re-capturing
    (which would make `iv_now == iv_base` and zero D1 for the rest of the day).

    Any input Dhan will not supply stays `None` and reaches the engine as a
    refusal, never a fabricated zero (GUARDRAILS.md rule 2).
    """
    today = clock.today()
    vix_sid_raw = dict(iof_params.get("data", {})).get("vix_security_id")
    vix_sid = str(vix_sid_raw) if vix_sid_raw is not None else None

    idx_daily = source.daily(
        index_sid,
        segment="IDX_I",
        instrument="INDEX",
        start=today - timedelta(days=60),
        end=today,
    )
    idx_prior = [c for c in idx_daily if c.ts_open.date() < today]

    vix_daily: tuple[Any, ...] = ()
    vix_now: float | None = None
    if vix_sid is not None:
        try:
            vix_daily = source.daily(
                vix_sid,
                segment="IDX_I",
                instrument="INDEX",
                start=today - timedelta(days=20),
                end=today,
            )
            vix_5m = source.candles(
                vix_sid,
                segment="IDX_I",
                instrument="INDEX",
                interval="5",
                start=today,
                end=today,
            )
            # iof_v2 scan/live.py: current VIX = last 5m close, else the last
            # daily close, else 0.0 (here: None -> coerced to 0.0 downstream).
            if vix_5m:
                vix_now = vix_5m[-1].close
            elif vix_daily:
                vix_now = vix_daily[-1].close
        except DataError as exc:
            log.warning("iof VIX baseline unavailable", detail=str(exc))

    # Wait out the 3s chain throttle rather than racing the scan loop's first
    # poll into a `chain_throttled` refusal.
    wait = source.chain_throttle.time_until_ready().total_seconds()
    if wait > 0:
        wallclock.sleep(wait + 0.05)
    chain = source.chain(NIFTY_SCRIP, expiry, underlying=underlying)
    atm = _nearest_strike(chain.quotes, chain.spot)
    iv_base_ce = iv_base_pe = None
    if atm is not None:
        ce_q = chain.quotes.get((atm, "CE"))
        pe_q = chain.quotes.get((atm, "PE"))
        iv_base_ce = ce_q.iv_broker if ce_q is not None else None
        iv_base_pe = pe_q.iv_broker if pe_q is not None else None

    y = idx_prior[-1] if idx_prior else None
    y_high = y.high if y is not None else None
    y_low = y.low if y is not None else None
    y_close = y.close if y is not None else None
    closes = tuple(c.close for c in idx_prior)
    hv30_val = iof_hv30(closes) if len(closes) >= 15 else None
    # iof_v2 scan/live.py: `vix_prev = vix_daily[-2].c if len(vix_daily) >= 2
    # else vix_now` -- taken LITERALLY (operator instruction, 2026-09-08). It
    # assumes the daily feed's last bar is today's partial bar and does NOT
    # guard for "last daily bar is already yesterday" the way the index y-close
    # branch does; on such a feed this reproduces iof_v2's off-by-one.
    vix_prev: float | None = None
    if len(vix_daily) >= 2:
        vix_prev = vix_daily[-2].close
    elif vix_now is not None:
        vix_prev = vix_now

    regime: str | None = None
    if vix_now is not None and vix_prev is not None:
        broke0 = False
        if y_high is not None and y_low is not None:
            broke0 = chain.spot > y_high or chain.spot < y_low
        try:
            cfg = require_iof_config(iof_params, underlying=underlying, stamp="baseline")
            regime = iof_classify(0.0, vix_now, vix_prev, broke0, cfg)
        except AlgoFrameworkError as exc:
            log.warning("iof regime lock skipped", detail=str(exc))

    candidate = SessionBaselines(
        trade_date=today,
        underlying=underlying,
        captured_at=clock.now(),
        iv_base_ce=iv_base_ce,
        iv_base_pe=iv_base_pe,
        vix_base=vix_now,
        vix_prev=vix_prev,
        hv30=hv30_val,
        y_high=y_high,
        y_low=y_low,
        y_close=y_close,
        regime=regime,
    )
    return capture_once(candidate, clock=clock, state_dir=state_dir)


def _enrich_iof_snapshot(
    snap: Snapshot,
    source: DhanRestSource,
    index_sid: str,
    vix_sid: str | None,
    *,
    clock: Clock,
    extra_legs: tuple[tuple[float, str], ...] = (),
) -> Snapshot:
    """Attach the 5m series and current VIX the IOF pipeline reads per scan.

    Candles are keyed `5m` (index) and `opt:<atm>:CE` / `opt:<atm>:PE` -- the
    convention `_to_iof_snapshot` expects (`option_candles_5m` /
    `index_candles_5m`). `vix` is the last closed VIX 5m bar (the REST chain
    payload carries none). Called once per scan -- so under `--scan-every 5`,
    ~3-4 extra `/charts/intraday` calls per window, nowhere near any limit.

    `extra_legs` are strikes that are no longer ATM but that something still
    holds -- the averaging ladder's open leg (F-115). NIFTY's ATM drifted across
    2-5 strikes on 9 of the 10 logged sessions, so without this an open ladder
    stops seeing its own candles the moment spot walks 25 points and silently
    stops checking its target and stop.

    Anything Dhan will not serve is left as it was; the engine degrades
    honestly (D9 -> spot proxy, AT2/AT6 force LOG-ONLY; D12 refuses on VIX 0),
    per STRATEGY.md 1.3 -- nothing is fabricated.
    """
    today = clock.today()
    atm = _nearest_strike(snap.chain, snap.spot)
    if atm is None:
        return snap
    candles: dict[str, Any] = dict(snap.candles)
    vix: float | None = snap.vix

    def _pull(sid: str, seg: str, inst: str) -> tuple[Any, ...] | None:
        try:
            return source.candles(
                sid, segment=seg, instrument=inst, interval="5", start=today, end=today
            )
        except DataError as exc:
            log.warning("iof 5m candles unavailable", security_id=sid, detail=str(exc))
            return None

    idx_5m = _pull(index_sid, "IDX_I", "INDEX")
    if idx_5m is not None:
        candles["5m"] = idx_5m
    wanted = {(atm, "CE"), (atm, "PE")} | set(extra_legs)
    for strike, side in sorted(wanted):
        q = snap.chain.get((strike, side))
        if q is None or not q.security_id:
            continue
        legs = _pull(str(q.security_id), "NSE_FNO", "OPTIDX")
        if legs is not None:
            candles[f"opt:{int(strike)}:{side}"] = legs
    if vix_sid is not None:
        vix_5m = _pull(vix_sid, "IDX_I", "INDEX")
        if vix_5m:
            vix = vix_5m[-1].close

    if candles == dict(snap.candles) and vix == snap.vix:
        return snap
    return replace(snap, candles=candles, vix=vix)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="run_paper", description=__doc__.split("\n")[0])
    parser.add_argument("--strategy", default="example_momentum")
    parser.add_argument("--underlying", default="NIFTY")
    parser.add_argument("--config", type=Path, default=ROOT / "config/framework.yaml")
    parser.add_argument("--db", type=Path, default=ROOT / "state/algoframework.db")
    parser.add_argument(
        "--scripmaster",
        type=Path,
        default=ROOT / "tests/fixtures/scripmaster/dhan_scrip_master_nifty_20260826.csv",
    )
    parser.add_argument("--capital", type=float, default=200_000.0)
    parser.add_argument(
        "--eod-flat",
        default=None,
        help="HH:MM. REQUIRED -- three documents disagree (FINDINGS F-007)",
    )
    parser.add_argument("--iterations", type=int, default=5)
    parser.add_argument(
        "--interval",
        type=float,
        default=None,
        help="seconds between chain polls. Default: 3s, or (with --scan-every) "
        "just under one poll per scan window so the account rate limit is never "
        "approached (F-089). Dhan floors the option chain at 1 req / 3s.",
    )
    parser.add_argument(
        "--scan-every",
        type=float,
        default=0.0,
        metavar="MIN",
        help="run the strategy only once per MIN minutes (e.g. 5 for a 5-minute "
        "heartbeat). One chain poll per window -- not one every 3s -- so a long "
        "session does not hit the rate limit. 0 = scan on every poll.",
    )
    parser.add_argument(
        "--no-persist",
        action="store_true",
        help="run without touching any database: no migrations, no cards written. "
        "The session still logs to stdout and prints its summary.",
    )
    parser.add_argument(
        "--param",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="strategy parameter override, repeatable. Applied on top of "
        "config strategy_params.<strategy>. VALUE is parsed int/float/bool/string.",
    )
    parser.add_argument(
        "--trace",
        action="store_true",
        help="pretty-print every card's full reasoning (every dimension and the "
        "whole decision process) to stdout as it is produced.",
    )
    parser.add_argument(
        "--signal-csv",
        nargs="?",
        type=Path,
        default=None,
        const="AUTO",
        metavar="PATH",
        help="append one row per scan (ts, spot, regime, d1..d12, adj, verdict, "
        "anti_traps, decision, reasons). Bare flag or omitted -> "
        "logs/<trade_date>/<strategy>_signals_<trade_date>.csv; give PATH to override; "
        "pass --no-signal-csv to disable.",
    )
    parser.add_argument("--no-signal-csv", action="store_true", help="disable the signal CSV")
    parser.add_argument(
        "--both-sides-csv",
        nargs="?",
        type=Path,
        default=None,
        const="AUTO",
        metavar="PATH",
        help="append one WIDE row per scan carrying BOTH sides' scores "
        "(ce_d1..ce_d12, pe_d1..pe_d12, each side's raw/disc/adj, the spread "
        "|ce_adj-pe_adj| and whether the spread rule fired). Bare flag or "
        "omitted -> logs/<trade_date>/<strategy>_both_sides_<trade_date>.csv; give PATH to "
        "override; pass --no-both-sides-csv to disable.",
    )
    parser.add_argument(
        "--no-both-sides-csv", action="store_true", help="disable the both-sides CSV"
    )
    parser.add_argument(
        "--ladder-csv",
        nargs="?",
        type=Path,
        default=None,
        const="AUTO",
        metavar="PATH",
        help="log the averaging-ladder paper experiment (target +Rs3 / stop "
        "-Rs8, averaging down 3 times, the 4th stop flat). Simulated only -- "
        "places no orders, and runs alongside the Part 3.2 4/10 bracket. Bare "
        "flag or omitted -> logs/<trade_date>/<strategy>_ladder_<trade_date>.csv; "
        "--no-ladder-csv disables it.",
    )
    parser.add_argument("--no-ladder-csv", action="store_true", help="disable the ladder log")
    parser.add_argument(
        "--tick-ladder-csv",
        nargs="?",
        type=Path,
        default=None,
        const="AUTO",
        metavar="PATH",
        help="log the TICK-driven ladder: the same rule as the ladder, but exits "
        "checked on every live feed tick instead of the 5m close (F-118). Paper "
        "only. On whenever the ladder is. Default "
        "logs/<trade_date>/<strategy>_tick_ladder_<trade_date>.csv.",
    )
    parser.add_argument(
        "--no-tick-ladder", action="store_true", help="disable the tick-driven ladder"
    )
    parser.add_argument(
        "--tick-strikes",
        type=int,
        default=20,
        metavar="N",
        help="the tick feed subscribes CE+PE within N strikes of ATM at the first "
        "scan (default 20). A ladder leg outside it is refused.",
    )
    args = parser.parse_args(argv)

    configure()

    if args.eod_flat is None:
        print(
            "--eod-flat is required. The EOD flatten time is contradicted across "
            "three documents (15:15 / 15:25 / 15:35) -- see docs/FINDINGS.md F-007. "
            "The session will not start on a guess.",
            file=sys.stderr,
        )
        return 2
    hh, mm = (int(p) for p in args.eod_flat.split(":"))

    clock = RealClock()
    loaded = load_config(args.config)
    # strategy_params.<strategy> from config, with --param overrides on top.
    params = {
        **dict(loaded.config.strategy_params.get(args.strategy, {})),
        **_parse_params(args.param),
    }
    conn = None if args.no_persist else connect(args.db)
    if conn is None:
        log.info("persistence disabled", reason="--no-persist")

    env = load_env_file(ROOT / ".dhan_env", required=False)
    client = resolve_secret("DHAN_CLIENT_ID", env_file=env)
    token = resolve_secret("DHAN_ACCESS_TOKEN", env_file=env)
    assert client is not None and token is not None

    scrip = ScripMaster.from_csv(args.scripmaster)
    lot_size = scrip.lot_size(args.underlying)
    source = DhanRestSource(client.reveal(), token.reveal(), clock=clock)
    expiry = source.expiries(NIFTY_SCRIP)[0]

    REGISTRY.register("example_momentum", build_example)
    REGISTRY.register("sma_crossover", build_sma_crossover)
    REGISTRY.register("iof", build_iof)
    strategy = REGISTRY.create(args.strategy)

    # Raw source fields -> derived features the framework can compute.
    # Without this the gate refuses every strategy that thinks in derived
    # terms, however healthy the feed. See features/availability.py.
    caps = with_derived(source.capabilities())
    plan = check(strategy, caps, Mode.PAPER)  # type: ignore[arg-type]
    log.info("capability check", outcome=plan.outcome.value, degraded=list(plan.degraded_inputs))
    if not plan.may_run:
        print("capability check REFUSED:\n" + plan.describe(), file=sys.stderr)
        return 1

    broker = PaperBroker(clock=clock)
    risk = cap.resolve(args.capital, loaded.config.risk)
    manager = OrderManager(
        broker,
        clock=clock,
        limiter=OpsLimiter(clock=clock, **loaded.config.execution.ops.model_dump()),
        risk=risk,
    )
    engine = build_engine()
    strike_step = scrip.strike_step(args.underlying, expiry)
    # Trailing spot means for sma_crossover. Accumulated from `spot` on every
    # polled snapshot -- see features/rolling.py. Harmless for other strategies:
    # the sma_* features simply stay unavailable and unread.
    rolling = RollingMeans(
        fast_seconds=float(params.get("sma_fast_seconds", 14.0)),
        slow_seconds=float(params.get("sma_slow_seconds", 20.0)),
    )
    # The most recent chain's broker greeks, for the atm_broker_greeks feature
    # (IOF consumes Dhan's own IV/delta -- F-112). Updated each poll below.
    latest_greeks: dict[str, Mapping[tuple[float, str], Any]] = {}
    index_sid = str(scrip.index(args.underlying).security_id)
    # Yesterday's close, for spot_move_pct. From the charts endpoint, ending
    # YESTERDAY -- including today would be look-ahead (the strategy spec).
    daily = source.candles(
        index_sid,
        segment="IDX_I",
        instrument="INDEX",
        interval="25",
        start=clock.today() - timedelta(days=6),
        end=clock.today(),
    )
    prior = [c for c in daily if c.ts_open.date() < clock.today()]
    y_close = prior[-1].close if prior else None
    log.info("session inputs", strike_step=strike_step, y_close=y_close)

    # IOF (F-110): capture the locked session baseline -- ATM IV at the open,
    # yesterday's H/L/C, hv30, prior VIX, and the day's regime, classified once.
    # Without it IOF re-classifies the regime every scan and D1 has no iv_base.
    # `_capture_iof_baseline` persists it day-keyed, so a restart reloads it.
    is_iof = args.strategy == "iof"
    _vix_sid_raw = dict(params.get("data", {})).get("vix_security_id") if is_iof else None
    vix_sid: str | None = str(_vix_sid_raw) if _vix_sid_raw is not None else None
    baselines_obj: SessionBaselines | None = None
    if is_iof:
        try:
            baselines_obj = _capture_iof_baseline(
                source,
                index_sid,
                params,
                underlying=args.underlying,
                expiry=expiry,
                clock=clock,
                state_dir=ROOT / "state",
            )
            log.info(
                "iof baseline locked",
                regime=baselines_obj.regime,
                iv_base_ce=baselines_obj.iv_base_ce,
                iv_base_pe=baselines_obj.iv_base_pe,
                vix_base=baselines_obj.vix_base,
                vix_prev=baselines_obj.vix_prev,
                hv30=baselines_obj.hv30,
                y_high=baselines_obj.y_high,
                y_low=baselines_obj.y_low,
                base_late=baselines_obj.base_late,
            )
        except DataError as exc:
            log.warning("iof baseline capture failed; running degraded", detail=str(exc))

    decisions = None if conn is None else DecisionLog(conn)
    execlog = None if conn is None else ExecutionLog(conn)
    alerter = Alerter()
    session_ids: dict[str, int] = {"n": 0}

    # Logs go in a dated folder: logs/<YYYYMMDD>/.
    log_day = f"{clock.today():%Y%m%d}"
    log_day_dir = ROOT / "logs" / log_day

    # Default: write logs/<trade_date>/<strategy>_signals_<trade_date>.csv. --signal-csv PATH
    # overrides the path; --no-signal-csv turns it off.
    if args.no_signal_csv:
        signal_csv_path: Path | None = None
    elif args.signal_csv in (None, "AUTO", Path("AUTO")):
        signal_csv_path = log_day_dir / f"{args.strategy}_signals_{log_day}.csv"
    else:
        signal_csv_path = args.signal_csv
    signal_csv = SignalCsvWriter(signal_csv_path) if signal_csv_path is not None else None

    # The both-sides log: same defaulting, its own file. Wide -- CE and PE side
    # by side, plus the spread the 2026-09-27 side-divergence rule keys on.
    if args.no_both_sides_csv:
        both_sides_path: Path | None = None
    elif args.both_sides_csv in (None, "AUTO", Path("AUTO")):
        both_sides_path = log_day_dir / f"{args.strategy}_both_sides_{log_day}.csv"
    else:
        both_sides_path = args.both_sides_csv
    both_sides_csv = BothSidesCsvWriter(both_sides_path) if both_sides_path is not None else None

    # The averaging-ladder experiment. SIMULATED -- it places no orders; it only
    # walks the chosen leg's closed 5m candles and logs what the ladder would
    # have done. Gated on `strategy_params.<strategy>.ladder.enabled`.
    ladder_params = dict(params.get("ladder") or {})
    ladder_on = bool(ladder_params.get("enabled")) and not args.no_ladder_csv
    if not ladder_on:
        ladder_path: Path | None = None
    elif args.ladder_csv in (None, "AUTO", Path("AUTO")):
        ladder_path = log_day_dir / f"{args.strategy}_ladder_{log_day}.csv"
    else:
        ladder_path = args.ladder_csv
    ladder_csv = LadderCsvWriter(ladder_path) if ladder_path is not None else None
    ladder = (
        PaperLadderRunner(LadderConfig.from_params(ladder_params), lot_size, ladder_csv)
        if ladder_csv is not None
        else None
    )

    # The tick-driven ladder (F-118): the same rule, exits on the live feed tick.
    # SIMULATED -- no orders. Its feed starts at the first scan (it needs ATM).
    tick_on = ladder is not None and not args.no_tick_ladder
    if not tick_on:
        tick_path: Path | None = None
    elif args.tick_ladder_csv in (None, "AUTO", Path("AUTO")):
        tick_path = log_day_dir / f"{args.strategy}_tick_ladder_{log_day}.csv"
    else:
        tick_path = args.tick_ladder_csv
    tick_csv = LadderCsvWriter(tick_path) if tick_path is not None else None
    tick_book = (
        TickLadderBook(
            LadderConfig.from_params(ladder_params),
            lot_size,
            tick_csv,
            on_event=lambda ev: log_ladder_event(ev, book="tick"),
        )
        if tick_csv is not None
        else None
    )
    tick_feed: FeedProcess | None = None
    tick_pump: TickPump | None = None

    def _sink(s: Snapshot, d: Decision) -> None:
        if args.trace:
            _print_trace(s, d)
        if signal_csv is not None:
            signal_csv.write(s, d)
        if both_sides_csv is not None:
            both_sides_csv.write(s, d)
        if ladder is not None:
            for ev in ladder.on_card(s, d):
                log_ladder_event(ev)
        if tick_book is not None:
            tick_book.on_card(s, d)
        if decisions is not None and conn is not None:
            _persist(decisions, conn, session, s, d, session_ids)

    def _exec_sink(record: ExecutionRecord) -> None:
        if execlog is None or conn is None:
            return
        # The card that triggered this order was persisted moments ago in _sink,
        # so its id is the current counter value.
        decision_id = f"{session.session_id}-D{session_ids['n']:05d}"
        order_id = f"{session.session_id}-O-{record.request.idempotency_key}"
        execlog.persist_order(
            record.tracked,
            order_id=order_id,
            session_id=session.session_id,
            decision_id=decision_id,
            config_stamp=loaded.stamp,
            ack_raw=dict(record.ack.raw),
        )
        for fill in record.new_fills:
            execlog.persist_fill(
                fill, session_id=session.session_id, order_id=order_id, config_stamp=loaded.stamp
            )
        if record.position is not None:
            last_ts = record.new_fills[-1].ts if record.new_fills else clock.now()
            execlog.persist_position(
                record.position,
                session_id=session.session_id,
                config_stamp=loaded.stamp,
                ts=last_ts,
                reason="fill",
            )

    try:
        session = Session(
            strategy=strategy,  # type: ignore[arg-type]
            clock=clock,
            order_manager=manager,
            schedule=SessionSchedule(eod_flat_at=__import__("datetime").time(hh, mm)),
            context=SessionContext(
                trade_date=clock.today(),
                underlying=args.underlying,
                config_stamp=loaded.stamp,
                lot_size=lot_size,
                session_capital=args.capital,
                params=params,
                baselines=baselines_obj,
            ),
            run_plan=plan,
            card_sink=_sink,
            execution_sink=_exec_sink,
            heartbeat=Heartbeat(clock=clock, alerter=alerter),
            alerter=alerter,
            metrics=Metrics(),
            features=lambda snap: engine.compute(
                inputs_for(
                    snap,
                    y_close=y_close,
                    strike_step=strike_step,
                    sma_fast=rolling.last_fast,
                    sma_slow=rolling.last_slow,
                    sma_signal=rolling.last_signal,
                    broker_greeks=latest_greeks.get("v"),
                )
            ),
        )
    except AlgoFrameworkError as exc:
        # e.g. a strategy that refuses to start until its params are set
        # (IOF -> F-109). Print the actionable message, do not stack-trace.
        print(f"\nsession did not start:\n{exc}", file=sys.stderr)
        return 1

    if conn is not None:
        conn.execute(
            "INSERT INTO sessions (session_id, trade_date, underlying, config_stamp, mode,"
            " armed, capital_at_open, capability_plan, started_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (
                session.session_id,
                clock.today().isoformat(),
                args.underlying,
                loaded.stamp,
                "paper",
                0,
                args.capital,
                plan.describe(),
                clock.now().isoformat(),
            ),
        )

    log.info(
        "session start",
        session_id=session.session_id,
        strategy=args.strategy,
        lot_size=lot_size,
        expiry=expiry.isoformat(),
        stamp=loaded.stamp,
    )

    scan_every = timedelta(minutes=args.scan_every) if args.scan_every > 0 else None
    # Poll only as often as we actually scan (F-089: a full-day session must not
    # approach the account rate limit). Without --scan-every, every 3s. With it,
    # one poll per window pinned to the wall-clock grid -- 09:20:00, 09:25:00,
    # ... -- however long each scan takes (F-119). An explicit --interval keeps
    # the old fixed-sleep behaviour.
    align_every: timedelta | None = None
    if args.interval is not None:
        poll_interval = args.interval
    elif scan_every is not None:
        poll_interval = 0.0
        align_every = scan_every
    else:
        poll_interval = 3.0
    log.info(
        "poll cadence",
        poll_interval_s=round(poll_interval, 1),
        scan_every_min=args.scan_every,
        aligned=align_every is not None,
        first_scan=(
            next_scan_boundary(clock.now(), align_every).isoformat()
            if align_every is not None
            else None
        ),
    )

    last_scan: datetime | None = None
    last_snap: Snapshot | None = None
    try:
        for snap, overlay, greeks, scheduled in snapshots_from_rest(
            source,
            underlying=args.underlying,
            expiry=expiry,
            clock=clock,
            caps=caps,
            interval_seconds=poll_interval,
            max_iterations=args.iterations,
            align_every=align_every,
        ):
            latest_greeks["v"] = greeks
            # Feed the paper broker the REAL price so fills are simulated against
            # the market that actually existed.
            for (_strike, _opt), quote in snap.chain.items():
                broker.set_reference_price(quote.security_id, quote.ltp)
            # Update the trailing spot means BEFORE the strategy sees the snapshot.
            rolling.observe(snap.ts, snap.spot)
            if session.should_stop(clock.now()):
                break
            # --scan-every with an explicit --interval: run the strategy on the
            # requested cadence, with a 20s tolerance so a poll that lands slightly
            # early still counts as "this window". Aligned polls ARE the cadence.
            if (
                scan_every is not None
                and scheduled is None
                and last_scan is not None
                and snap.ts - last_scan < scan_every - timedelta(seconds=20)
            ):
                continue
            last_scan = snap.ts
            # IOF (F-110): attach the index + ATM-leg 5m series and current VIX the
            # pipeline reads. Once per scan -- ~4 extra /charts/intraday calls per
            # --scan-every window. Absent inputs degrade the engine honestly.
            if is_iof:
                # An open ladder's leg is fetched even after spot walks away from
                # it, or it would stop seeing its own target/stop (F-115).
                held: tuple[tuple[float, str], ...] = ()
                if ladder is not None and ladder.ladder.is_open():
                    held = ((ladder.ladder.strike, ladder.ladder.side),)
                snap = _enrich_iof_snapshot(
                    snap, source, index_sid, vix_sid, clock=clock, extra_legs=held
                )
            if tick_book is not None and tick_feed is None:
                tick_feed, tick_pump = _start_tick_feed(
                    tick_book,
                    snap,
                    width=args.tick_strikes,
                    client=client,
                    token=token,
                    clock=clock,
                )
            session.step(snap, overlay)
            last_snap = snap
            if scheduled is not None:
                _log_scan_timing(snap, scheduled, clock.now())
    except KeyboardInterrupt:
        # The scheduled stop (cron `timeout -s INT`) or an operator Ctrl-C. A
        # clean end: fall through so every book flattens and the logs close.
        log.info("session interrupted", reason="SIGINT")

    if conn is not None:
        conn.execute(
            "UPDATE sessions SET ended_at = ? WHERE session_id = ?",
            (clock.now().isoformat(), session.session_id),
        )
    # The ladder is flat at EOD like every other position -- at the last price
    # the feed gave us, or a REFUSED row if it gave none.
    if ladder is not None and last_snap is not None:
        ladder.flatten(last_snap, note="session end")
    if tick_pump is not None:
        tick_pump.stop()
    if tick_feed is not None:
        tick_feed.stop()
    if tick_book is not None:
        tick_book.flatten(clock.now(), note="session end")
    if signal_csv is not None:
        signal_csv.close()
        print(f"  signal log         {signal_csv_path}")
    if both_sides_csv is not None:
        both_sides_csv.close()
        print(f"  both-sides log     {both_sides_path}")
    if ladder_csv is not None:
        ladder_csv.close()
        pnls = [e.pnl_rupees for e in ladder.events if e.pnl_rupees is not None] if ladder else []
        print(f"  ladder log         {ladder_path}")
        print(f"  ladder trades      {len(pnls)} closed, net Rs{round(sum(pnls), 2)}")
    if tick_csv is not None and tick_book is not None:
        tick_csv.close()
        tpnls = [e.pnl_rupees for e in tick_book.events if e.pnl_rupees is not None]
        print(f"  tick ladder log    {tick_path}")
        print(f"  tick ladder trades {len(tpnls)} closed, net Rs{round(sum(tpnls), 2)}")
        if tick_pump is not None:
            st = tick_pump.stats
            print(f"  tick feed          {st.ticks} ticks, {st.gaps} gaps")

    summary = session.summary()
    log.info("session end", **{k: v for k, v in summary.items() if k != "metrics"})
    print("\nSESSION SUMMARY")
    for key in (
        "session_id",
        "strategy",
        "config_stamp",
        "capability",
        "iterations",
        "cards_persisted",
        "verdicts",
        "orders_placed",
        "orders_refused",
        "fills_recorded",
        "kill_file_trips",
    ):
        print(f"  {key:<18} {summary[key]}")
    if decisions is not None and execlog is not None:
        print(f"  cards in DB        {decisions.count(session.session_id)}")
        print(f"  verdicts in DB     {decisions.verdict_counts(session.session_id)}")
        print(f"  orders in DB       {execlog.order_count(session.session_id)}")
        print(f"  fills in DB        {execlog.fill_count(session.session_id)}")
        print(f"  position rows      {execlog.position_rows(session.session_id)}")
    else:
        print("  cards in DB        (persistence disabled: --no-persist)")

    metrics_blk = summary.get("metrics")
    latency = metrics_blk.get("latency", {}) if isinstance(metrics_blk, dict) else {}
    if latency:
        print("  latency (ms)")
        for name, h in latency.items():
            if not h["count"]:
                continue
            print(
                f"    {name:<22} n={h['count']:<4} "
                f"p50={h['p50_ms']} p95={h['p95_ms']} max={round(h['max_ms'], 2)}"
            )
    return 0


def _start_tick_feed(
    book: TickLadderBook,
    snap: Snapshot,
    *,
    width: int,
    client: Any,
    token: Any,
    clock: RealClock,
) -> tuple[FeedProcess | None, TickPump | None]:
    """Subscribe the tick ladder's feed around today's first ATM and start it.

    Any failure leaves the book marked FEED_DOWN -- its later entries are then
    REFUSED -- and the scan loop carries on: this is an experiment beside the
    session, and it must never take the session down with it.
    """
    instruments = tick_subscription(snap.chain, snap.spot, width=width)
    if not instruments:
        book.on_feed_down(snap.ts, "no chain legs to subscribe")
        return None, None
    feed = FeedProcess(
        token_reveal=token.reveal(),
        client_id=client.reveal(),
        instruments=instruments,
        request_code=REQUEST_SUBSCRIBE_TICKER,
    )
    try:
        feed.start()
    except (OSError, DataError) as exc:
        book.on_feed_down(snap.ts, f"feed process failed to start: {exc}")
        return None, None
    book.set_subscription(frozenset(sid for _seg, sid in instruments))
    pump = TickPump(feed, book, now=clock.now)
    pump.start()
    log.info("tick feed started", instruments=len(instruments), width=width)
    return feed, pump


def _print_trace(snap: Snapshot, decision: Decision) -> None:
    """Every dimension and the whole decision process, for `--trace`.

    The strategy is pure and cannot print (lint); it puts everything on
    `Decision.reasoning`. This renders that, per scan.
    """
    r = dict(decision.reasoning)
    print(f"\n--- {snap.ts:%H:%M:%S} spot={snap.spot} verdict={decision.verdict.value} ---")
    for side in ("CE", "PE"):
        scores = r.get(f"scores_{side}")
        if scores:
            row = " ".join(f"{k}={v}" for k, v in scores.items())
            print(
                f"  {side}: {row}  raw={r.get(f'raw_{side}')} "
                f"disc={r.get(f'cluster_discount_{side}')} adj={r.get(f'adj_{side}')}"
                + (
                    f" hard_skips={r.get(f'hard_skips_{side}')}"
                    if r.get(f"hard_skips_{side}")
                    else ""
                )
            )
    for key in ("regime", "tier", "side", "adj", "conviction_bar", "live", "lots", "gate"):
        if key in r:
            print(f"  {key:<14} {r[key]}")
    if r.get("anti_traps"):
        print(f"  anti_traps     {r['anti_traps']}")
    if r.get("risk_flags"):
        print(f"  risk_flags     {r['risk_flags']}")
    if r.get("targets"):
        print(f"  targets        {r['targets']}")
    if r.get("bracket"):
        print(f"  PAPER BRACKET  {r['bracket']}")
    if decision.degraded_inputs:
        print(f"  degraded       {list(decision.degraded_inputs)}")


def _persist(
    decisions: DecisionLog,
    conn: object,
    session: Session,
    snap: Snapshot,
    decision: Decision,
    counter: dict[str, int],
) -> None:
    """I7: every card, every iteration, before the order path."""
    counter["n"] += 1
    snapshot_id = f"{session.session_id}-S{counter['n']:05d}"
    decisions.persist_snapshot(
        snap,
        snapshot_id=snapshot_id,
        session_id=session.session_id,
        config_stamp=decision.config_stamp,
    )
    decisions.persist_decision(
        decision,
        decision_id=f"{session.session_id}-D{counter['n']:05d}",
        session_id=session.session_id,
        snapshot_id=snapshot_id,
        ts=snap.ts,
    )


if __name__ == "__main__":
    raise SystemExit(main())
