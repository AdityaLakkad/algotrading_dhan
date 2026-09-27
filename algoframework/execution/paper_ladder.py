"""The averaging-ladder paper experiment (operator, 2026-09-27).

Runs **alongside** the fixed 4/10 bracket of STRATEGY.md Part 3.2, as a second,
independent simulation with its own log. It places **no orders** -- it never
touches `OrderManager` or a broker; it walks the chosen leg's own closed 5-minute
candles and records what the ladder *would* have done.

The rule, as specified:

* a card whose **verdict is ENTER** (live or LOG-ONLY) opens `lots` of the
  card's **trade leg** -- which is NOT the leg the engine scored. Scoring reads
  ATM; the ladder buys one step IN the money (CE below ATM, PE above), because
  the ATM leg carries more risk (operator, 2026-09-27; F-116). A card whose
  trade leg could not be resolved is REFUSED, never quietly filled at ATM;
* **target = avg_entry + Rs3**, **stop = avg_entry - Rs8**, both on the premium;
* a **stop hit averages down**: the same lot count is added at the stop price,
  the average entry is recomputed, and target/stop are re-struck off the new
  average. This happens at most `max_adds` (3) times;
* the **4th stop closes the position**;
* a target hit closes the whole position;
* **one open position at a time** -- further ENTER cards are ignored until it
  closes;
* still open at EOD -> flattened at the last price the feed gave us.

Candle arbitration follows the Part 3.2 bracket: a candle whose high reaches the
target *and* whose low reaches the stop is `AMBIGUOUS` -- the order inside a
5-minute bar is unknowable -- and is settled at that candle's close. **One event
per candle**: after an add, the re-struck levels are applied from the *next*
candle onward, because a cascade inside one bar is exactly the ordering the
AMBIGUOUS rule refuses to guess at.

Prices are never invented. If the card carries no entry reference, or EOD
arrives with no price for the leg, the ladder records a refusal row instead of a
number (`GUARDRAILS.md` rule 2).
"""

from __future__ import annotations

import csv
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from algoframework.core.contracts import Candle, Decision, Snapshot

#: Defaults, used only when `strategy_params.<strategy>.ladder` omits a key.
#: The real values live in `config/framework.yaml`.
DEFAULTS = {"lots": 10, "target_rupees": 3.0, "stop_rupees": 8.0, "max_adds": 3}

COLUMNS = [
    "ts_ist",
    "event",
    "side",
    "strike",
    "price",
    "lots",
    "total_lots",
    "avg_entry",
    "target",
    "stop",
    "adds_used",
    "pnl_rupees",
    "note",
]


@dataclass(frozen=True, slots=True)
class LadderConfig:
    lots: int = 10
    target_rupees: float = 3.0
    stop_rupees: float = 8.0
    max_adds: int = 3

    @classmethod
    def from_params(cls, raw: Mapping[str, Any] | None) -> LadderConfig:
        p = {**DEFAULTS, **dict(raw or {})}
        return cls(
            lots=int(p["lots"]),
            target_rupees=float(p["target_rupees"]),
            stop_rupees=float(p["stop_rupees"]),
            max_adds=int(p["max_adds"]),
        )


@dataclass(frozen=True, slots=True)
class LadderEvent:
    ts: datetime
    event: str  # ENTRY | ADD | TARGET | STOP | AMBIGUOUS | EOD | REFUSED
    side: str
    strike: float | None
    price: float | None
    lots: int
    total_lots: int
    avg_entry: float | None
    target: float | None
    stop: float | None
    adds_used: int
    pnl_rupees: float | None = None
    note: str = ""


class Ladder:
    """The pure state machine. No I/O, no clock -- time comes from the candles."""

    def __init__(self, cfg: LadderConfig, lot_size: int) -> None:
        self._cfg = cfg
        self._lot_size = int(lot_size)
        self.side: str = ""
        self.strike: float = 0.0
        self.total_lots: int = 0
        self.avg_entry: float | None = None
        self.adds_used: int = 0
        self._cost: float = 0.0
        self._last_ts: datetime | None = None

    # -- state ---------------------------------------------------------

    def is_open(self) -> bool:
        # A method, not a property: mypy narrows a property like an attribute
        # and would then call the post-`_step` re-check dead code.
        return self.total_lots > 0

    @property
    def target(self) -> float | None:
        return (
            None if self.avg_entry is None else round(self.avg_entry + self._cfg.target_rupees, 2)
        )

    @property
    def stop(self) -> float | None:
        return None if self.avg_entry is None else round(self.avg_entry - self._cfg.stop_rupees, 2)

    # -- transitions ---------------------------------------------------

    def open(self, ts: datetime, side: str, strike: float, entry: float) -> LadderEvent:
        if self.is_open():
            raise RuntimeError("ladder already open -- one position at a time")
        self.side, self.strike = side, strike
        self.total_lots = self._cfg.lots
        self._cost = entry * self._cfg.lots
        self.avg_entry = round(entry, 2)
        self.adds_used = 0
        self._last_ts = ts
        return self._event(ts, "ENTRY", entry, self._cfg.lots)

    def on_candles(self, candles: Sequence[Candle]) -> list[LadderEvent]:
        """Walk the leg's closed candles that we have not already consumed."""
        out: list[LadderEvent] = []
        if not self.is_open():
            return out
        for c in candles:
            if self._last_ts is not None and c.ts_close <= self._last_ts:
                continue
            self._last_ts = c.ts_close
            ev = self._step(c)
            if ev is not None:
                out.append(ev)
            if not self.is_open():
                break
        return out

    def _step(self, c: Candle) -> LadderEvent | None:
        target, stop = self.target, self.stop
        assert target is not None and stop is not None
        hit_t = c.high >= target
        hit_s = c.low <= stop
        if hit_t and hit_s:
            return self._close(c.ts_close, c.close, "AMBIGUOUS", "target and stop in one 5m candle")
        if hit_t:
            return self._close(c.ts_close, target, "TARGET", "")
        if hit_s:
            if self.adds_used < self._cfg.max_adds:
                return self._add(c.ts_close, stop)
            return self._close(
                c.ts_close, stop, "STOP", f"stop #{self._cfg.max_adds + 1} -- ladder exhausted"
            )
        return None

    def _add(self, ts: datetime, price: float) -> LadderEvent:
        self._cost += price * self._cfg.lots
        self.total_lots += self._cfg.lots
        self.avg_entry = round(self._cost / self.total_lots, 2)
        self.adds_used += 1
        return self._event(
            ts,
            "ADD",
            price,
            self._cfg.lots,
            note=f"average down {self.adds_used}/{self._cfg.max_adds}",
        )

    def flatten(self, ts: datetime, price: float, note: str = "EOD") -> LadderEvent | None:
        if not self.is_open():
            return None
        return self._close(ts, price, "EOD", note)

    def _close(self, ts: datetime, price: float, event: str, note: str) -> LadderEvent:
        assert self.avg_entry is not None
        pnl = round((price - self.avg_entry) * self.total_lots * self._lot_size, 2)
        ev = LadderEvent(
            ts=ts,
            event=event,
            side=self.side,
            strike=self.strike,
            price=round(price, 2),
            lots=self.total_lots,
            total_lots=0,
            avg_entry=self.avg_entry,
            target=self.target,
            stop=self.stop,
            adds_used=self.adds_used,
            pnl_rupees=pnl,
            note=note,
        )
        self.total_lots = 0
        self.avg_entry = None
        self._cost = 0.0
        self.adds_used = 0
        self._last_ts = None
        return ev

    def _event(
        self, ts: datetime, event: str, price: float, lots: int, note: str = ""
    ) -> LadderEvent:
        return LadderEvent(
            ts=ts,
            event=event,
            side=self.side,
            strike=self.strike,
            price=round(price, 2),
            lots=lots,
            total_lots=self.total_lots,
            avg_entry=self.avg_entry,
            target=self.target,
            stop=self.stop,
            adds_used=self.adds_used,
            note=note,
        )


class LadderCsvWriter:
    """Append-only, one row per ladder event. Same shape as `SignalCsvWriter`."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fresh = not path.exists() or path.stat().st_size == 0
        self._fh = path.open("a", newline="", encoding="utf-8")
        self._writer = csv.writer(self._fh)
        if fresh:
            self._writer.writerow(COLUMNS)
            self._fh.flush()

    def write(self, ev: LadderEvent) -> None:
        self._writer.writerow(
            [
                f"{ev.ts:%Y-%m-%d %H:%M:%S}",
                ev.event,
                ev.side,
                "" if ev.strike is None else int(ev.strike),
                "" if ev.price is None else ev.price,
                ev.lots,
                ev.total_lots,
                "" if ev.avg_entry is None else ev.avg_entry,
                "" if ev.target is None else ev.target,
                "" if ev.stop is None else ev.stop,
                ev.adds_used,
                "" if ev.pnl_rupees is None else ev.pnl_rupees,
                ev.note,
            ]
        )
        self._fh.flush()

    def close(self) -> None:
        self._fh.close()


class PaperLadderRunner:
    """Drives `Ladder` off the scan stream. Called once per card by `run_paper`.

    Reads the chosen leg's `opt:<strike>:<side>` 5m series off the snapshot --
    the same series the IOF pipeline scores on -- so it needs no feed of its own.
    """

    def __init__(self, cfg: LadderConfig, lot_size: int, writer: LadderCsvWriter) -> None:
        self._ladder = Ladder(cfg, lot_size)
        self._writer = writer
        self.events: list[LadderEvent] = []

    @property
    def ladder(self) -> Ladder:
        return self._ladder

    def on_card(self, snap: Snapshot, decision: Decision) -> list[LadderEvent]:
        out: list[LadderEvent] = []
        if self._ladder.is_open():
            out += self._ladder.on_candles(self._leg_candles(snap))
        elif str(decision.reasoning.get("verdict", "")) == "ENTER":
            ev = self._open(snap, decision)
            if ev is not None:
                out.append(ev)
        for ev in out:
            self._writer.write(ev)
            self.events.append(ev)
        return out

    def flatten(self, snap: Snapshot, note: str = "EOD") -> LadderEvent | None:
        """Flatten at the last price the feed gave us; refuse if it gave none."""
        if not self._ladder.is_open():
            return None
        price = self._last_price(snap)
        if price is None:
            ev = LadderEvent(
                ts=snap.ts,
                event="REFUSED",
                side=self._ladder.side,
                strike=self._ladder.strike,
                price=None,
                lots=self._ladder.total_lots,
                total_lots=self._ladder.total_lots,
                avg_entry=self._ladder.avg_entry,
                target=self._ladder.target,
                stop=self._ladder.stop,
                adds_used=self._ladder.adds_used,
                note=f"{note}: no price for the leg -- position left open, unpriced",
            )
        else:
            closed = self._ladder.flatten(snap.ts, price, note)
            assert closed is not None
            ev = closed
        self._writer.write(ev)
        self.events.append(ev)
        return ev

    # -- helpers -------------------------------------------------------

    def _open(self, snap: Snapshot, decision: Decision) -> LadderEvent | None:
        r = decision.reasoning
        side = r.get("side")

        # The card names the leg to TRADE, which is not the leg it SCORED:
        # the engine reads ATM, the ladder buys one step in the money (F-116).
        # A card that could not resolve that leg is a refusal -- never a quiet
        # fallback to the ATM strike the operator asked us not to trade.
        refused = r.get("trade_leg_refused")
        if refused is not None:
            return self._refusal(snap, str(side or ""), None, f"trade leg refused: {refused}")

        leg = r.get("trade_leg")
        if isinstance(leg, Mapping):
            side, strike, entry = leg.get("side"), leg.get("strike"), leg.get("entry")
        else:
            # A strategy that names no trade leg trades what it scored.
            strike, entry = r.get("atm_strike"), r.get("entry_ref")

        if side is None or strike is None:
            return None
        if entry is None:
            return self._refusal(
                snap, str(side), float(strike), "ENTER card carried no entry price -- not opened"
            )
        return self._ladder.open(snap.ts, str(side), float(strike), float(entry))

    def _refusal(self, snap: Snapshot, side: str, strike: float | None, note: str) -> LadderEvent:
        return LadderEvent(
            ts=snap.ts,
            event="REFUSED",
            side=side,
            strike=strike,
            price=None,
            lots=0,
            total_lots=0,
            avg_entry=None,
            target=None,
            stop=None,
            adds_used=0,
            note=note,
        )

    def _leg_candles(self, snap: Snapshot) -> Sequence[Candle]:
        key = f"opt:{int(self._ladder.strike)}:{self._ladder.side}"
        return snap.candles.get(key, ())

    def _last_price(self, snap: Snapshot) -> float | None:
        candles = self._leg_candles(snap)
        if candles:
            return candles[-1].close
        q = snap.chain.get((self._ladder.strike, self._ladder.side))
        return None if q is None else q.ltp
