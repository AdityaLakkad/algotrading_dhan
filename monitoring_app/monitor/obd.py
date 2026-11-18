"""OBD -- Opposite-Side Bearish Candle Divergence, v0.8.0. Pure logic (no I/O, no clock).

PAPER / LOG-ONLY signal engine, separate from IOF (FINDINGS F-126). When the
option side that holds the HIGHER IOF score carries the engine's EXISTING
bearish-candle flag (D9 = -2, hard skip `d9_bearish_candles`) and that side's
D11 is <= 1, buy the OTHER side at ATM in the morning window; +6 premium-point
limit target, -20 point stop, 60-minute time stop, 15:15 hard exit.

Ported from the operator's tested reference (`tests/reference/oppdiv_logic.py.txt`,
logic v0.7.0, 26-check self-test) with the semantics unchanged. Additions,
none of which alter a reference outcome:
  * params from `config/obd.yaml` (every key required), hashed with VERSION
    into this engine's OWN stamp -- never IOF's;
  * `entry_ok` = the reference's `Position.open` checks without opening, so an
    entry can be filled in slices; `Position.fill_at` opens at the slices' VWAP;
  * `Position.on_quote` RETURNS the exit event it caused;
  * serialisation for restart; shadow-exit variants (a)-(i);
  * `trigger_from_csv_row` replays the both-sides log (acceptance 3a).

No candle logic lives here. Nothing here can send an order.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

import yaml

VERSION = "0.8.0"
OPP = {"CE": "PE", "PE": "CE"}
BEAR_FLAG = "d9_bearish_candles"  # the engine's own D9 = -2 hard skip; if D9 changes, bump VERSION

_TIME_KEYS = ("entry_from", "no_entry_after", "force_exit", "unresolved_after", "first_eval", "last_eval",
              "day_card_at")
_FLOAT_KEYS = ("min_rev_gap", "target_points", "stop_points", "min_entry_premium", "max_spread", "limit_slip",
               "fill_window_min", "quote_poll_sec", "path_sample_sec", "post_exit_record_min", "quote_max_age_sec",
               "max_ask_qty_frac", "shadow_track_min", "assumed_cost_pts", "assumed_stop_slip_pts",
               "sprt_p1", "capital_rupees", "max_risk_frac")
_INT_KEYS = ("max_bear_d11", "max_trades_per_index_day", "lots", "max_hold_min")
_BOOL_KEYS = ("enabled", "skip_expiry_day", "stop_after_daily_stopout", "dry_run", "track_shadow",
              "track_baseline")
REQUIRED = (*_TIME_KEYS, *_FLOAT_KEYS, *_INT_KEYS, *_BOOL_KEYS, "both_bearish", "reach_points", "shadow_exits",
            "charges")
CHARGE_KEYS = ("brokerage_per_order", "stt_sell", "exchange", "sebi", "stamp_buy", "gst")


# ---------------------------------------------------------------------------
# Params and stamp
# ---------------------------------------------------------------------------


def _hhmm(v: Any) -> time:
    if isinstance(v, time):
        return v
    if isinstance(v, int):  # YAML 1.1 reads an unquoted 14:30 as sexagesimal minutes
        return time(v // 60, v % 60)
    h, m = str(v).split(":")
    return time(int(h), int(m))


def parse_params(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validated params. A missing key raises -- no threshold is ever defaulted."""
    missing = [k for k in REQUIRED if k not in raw]
    if missing:
        raise KeyError(f"config/obd.yaml missing {missing}")
    p: dict[str, Any] = {}
    for k in _TIME_KEYS:
        p[k] = _hhmm(raw[k])
    for k in _FLOAT_KEYS:
        p[k] = float(raw[k])
    for k in _INT_KEYS:
        p[k] = int(raw[k])
    for k in _BOOL_KEYS:
        if not isinstance(raw[k], bool):
            raise ValueError(f"{k} must be true/false, not {raw[k]!r}")
        p[k] = raw[k]
    if raw["both_bearish"] != "no_trade":  # the reference implements no other mode
        raise ValueError(f"both_bearish must be no_trade, not {raw['both_bearish']!r}")
    p["both_bearish"] = "no_trade"
    p["reach_points"] = [float(x) for x in raw["reach_points"]]
    p["shadow_exits"] = {str(n): _parse_variant(str(n), v) for n, v in raw["shadow_exits"].items()}
    ch = raw["charges"]
    gone = [k for k in CHARGE_KEYS if k not in ch]
    if gone:
        raise KeyError(f"charges missing {gone}")
    p["charges"] = {k: float(ch[k]) for k in CHARGE_KEYS}
    return p


def _opt(v: Any) -> float | None:
    return None if v is None else float(v)


def _parse_variant(name: str, v: Mapping[str, Any]) -> dict[str, Any]:
    kind = v["kind"]
    if kind == "fixed":
        return {"kind": kind, "target_points": _opt(v["target_points"]), "stop_points": _opt(v["stop_points"]),
                "time_stop": bool(v["time_stop"])}
    if kind == "trail":
        return {"kind": kind, "arm_rupees": float(v["arm_rupees"]), "trail_rupees": float(v["trail_rupees"]),
                "stop_points": float(v["stop_points"])}
    raise ValueError(f"shadow exit {name}: unknown kind {kind!r}")


def load_params(path: Path) -> dict[str, Any]:
    return parse_params(yaml.safe_load(path.read_text(encoding="utf-8")) or {})


def _plain(v: Any) -> Any:
    if isinstance(v, time):
        return v.strftime("%H:%M")
    if isinstance(v, Mapping):
        return {str(k): _plain(x) for k, x in sorted(v.items())}
    if isinstance(v, list | tuple):
        return [_plain(x) for x in v]
    return v


def params_to_raw(p: Mapping[str, Any]) -> dict[str, Any]:
    """Inverse of parse_params, for the stamp and the state file."""
    return {k: _plain(v) for k, v in p.items()}


def stamp(p: Mapping[str, Any]) -> str:
    """This engine's cohort id: sha256(params + VERSION). Separate from IOF's.
    `lots` is excluded (task spec s.10: size may change without a new cohort;
    every row records the lots used)."""
    body = {k: v for k, v in params_to_raw(p).items() if k != "lots"}
    blob = json.dumps({"version": VERSION, "params": body}, sort_keys=True, separators=(",", ":"))
    return f"oppdiv-{VERSION}-{hashlib.sha256(blob.encode()).hexdigest()[:12]}"


# ---------------------------------------------------------------------------
# 1. trigger (reference semantics; first failing gate is the reason)
# ---------------------------------------------------------------------------


def check_trigger(ce_bearish: bool, pe_bearish: bool, score_ce: float | None, score_pe: float | None,
                  d11_ce: float | None, d11_pe: float | None, now: datetime, is_expiry_day: bool,
                  trades_today: int, has_open_position: bool, stopped_out_today: bool,
                  p: Mapping[str, Any]) -> dict[str, Any]:
    """ok -> paper-trade it; shadow -> a real candle signal that failed a cohort
    gate (score direction / trend / expiry / window): track, never trade."""
    out: dict[str, Any] = dict(ok=False, shadow=False, bear=None, entry=None, rev_gap=None,
                               gap_class=None, gap8=None, reason="")
    c, q = bool(ce_bearish), bool(pe_bearish)
    if c and q:
        out["reason"] = "BOTH_BEARISH"
        return out
    if c or q:
        bear = "CE" if c else "PE"
    else:
        out["reason"] = "NO_BEARISH_CANDLE"
        return out
    out.update(bear=bear, entry=OPP[bear])
    if score_ce is None or score_pe is None:
        out["reason"] = "SCORE_UNREADABLE"
        return out
    bear_score = score_ce if bear == "CE" else score_pe
    entry_score = score_pe if bear == "CE" else score_ce
    rev = bear_score - entry_score  # > 0: the side that just failed held the higher score
    out.update(rev_gap=rev, gap_class="reversal" if rev > 0 else "confirm", gap8=abs(rev) > 8)

    def shadow(reason: str) -> dict[str, Any]:
        out.update(shadow=True, reason=reason)
        return out

    if rev <= p["min_rev_gap"]:
        return shadow("SHADOW_CONFIRM")
    bear_d11 = d11_ce if bear == "CE" else d11_pe
    out["bear_d11"] = bear_d11
    if bear_d11 is None:
        out["reason"] = "D11_UNREADABLE"
        return out
    if bear_d11 > p["max_bear_d11"]:
        return shadow("SHADOW_TREND")
    if is_expiry_day and p["skip_expiry_day"]:
        return shadow("SHADOW_EXPIRY_DAY")
    if now.time() < p["entry_from"] or now.time() >= p["no_entry_after"]:
        return shadow("SHADOW_OUTSIDE_WINDOW")
    if stopped_out_today and p["stop_after_daily_stopout"]:
        out["reason"] = "DAILY_STOP"
        return out
    if trades_today >= p["max_trades_per_index_day"]:
        out["reason"] = "MAX_TRADES_TODAY"
        return out
    if has_open_position:
        out["reason"] = "POSITION_OPEN"
        return out
    out.update(ok=True, reason="OK")
    return out


def _num(v: str | None) -> float | None:
    return None if v in (None, "") else float(v)  # type: ignore[arg-type]


def trigger_from_csv_row(r: Mapping[str, str], p: Mapping[str, Any]) -> dict[str, Any] | None:
    """Acceptance 3a: the trigger from one `iof_both_sides_*.csv` row, read as
    the live engine reads the card. None for a non-row (no timestamp)."""
    ts = r.get("ts_ist") or ""
    if not ts.startswith("20"):
        return None
    return check_trigger(BEAR_FLAG in (r.get("ce_hard_skips") or "").split(","),
                         BEAR_FLAG in (r.get("pe_hard_skips") or "").split(","),
                         _num(r.get("ce_adj")), _num(r.get("pe_adj")), _num(r.get("ce_d11")), _num(r.get("pe_d11")),
                         datetime.fromisoformat(ts), r.get("dte") == "0", 0, False, False, p)


# ---------------------------------------------------------------------------
# 2. paper position: limit target +points, -points stop, time stop, 15:15
# ---------------------------------------------------------------------------


def entry_ok(bid: float, ask: float, signal_ask: float, p: Mapping[str, Any]) -> str | None:
    """The reference `Position.open` checks, without opening. None = may fill."""
    if ask < p["min_entry_premium"]:
        return "PREMIUM_TOO_LOW"
    if ask - bid > p["max_spread"]:
        return "SPREAD_WIDE"
    if ask > signal_ask + p["limit_slip"]:
        return "ASK_RAN"
    return None


_STATE_KEYS = ("units", "entry", "exit", "reason", "opened", "mfe", "mae", "target", "stop")


class Position:
    def __init__(self, lot_size: int, p: Mapping[str, Any], units: int | None = None) -> None:
        self.p = p
        self.units = p["lots"] * lot_size if units is None else units
        self.entry: float | None = None
        self.exit: float | None = None
        self.reason: str | None = None
        self.opened: datetime | None = None
        self.mfe = self.mae = 0.0  # rupees, whole position
        self.target: float | None = None
        self.stop: float | None = None

    def open(self, now: datetime, bid: float, ask: float, signal_ask: float) -> bool:
        if entry_ok(bid, ask, signal_ask, self.p) is not None:
            return False  # PREMIUM_TOO_LOW / wait; never chase
        self.fill_at(now, ask)
        return True

    def fill_at(self, now: datetime, px: float) -> None:
        self.entry, self.opened = px, now
        self.target = round(px + self.p["target_points"], 2)
        self.stop = round(px - self.p["stop_points"], 2)

    def on_quote(self, now: datetime, bid: float) -> str | None:
        """TARGET (resting limit, fills AT target) -> SL (fills at bid) -> TIME -> EOD."""
        if self.entry is None or self.exit is not None:
            return None
        assert self.target is not None and self.stop is not None and self.opened is not None
        pl = (bid - self.entry) * self.units
        self.mfe, self.mae = max(self.mfe, pl), min(self.mae, pl)
        if bid >= self.target:
            return self._close(self.target, "TARGET")
        if bid <= self.stop:
            return self._close(bid, "SL")
        if now - self.opened >= timedelta(minutes=self.p["max_hold_min"]):
            return self._close(bid, "TIME")
        if now.time() >= self.p["force_exit"]:
            return self._close(bid, "EOD")
        return None

    def _close(self, px: float, reason: str) -> str:
        self.exit, self.reason = px, reason
        return reason

    @property
    def gross(self) -> float | None:
        if self.exit is None or self.entry is None:
            return None
        return round((self.exit - self.entry) * self.units, 2)

    def to_state(self) -> dict[str, Any]:
        st = {k: getattr(self, k) for k in _STATE_KEYS}
        st["opened"] = None if self.opened is None else self.opened.isoformat()
        return st

    @classmethod
    def from_state(cls, p: Mapping[str, Any], st: Mapping[str, Any]) -> Position:
        pos = cls(0, p, units=int(st["units"]))
        for k in _STATE_KEYS:
            setattr(pos, k, st[k])
        pos.opened = None if st["opened"] is None else datetime.fromisoformat(st["opened"])
        return pos


# ---------------------------------------------------------------------------
# 3. shadow-exit variants -- hypothetical, same entry, same quotes
# ---------------------------------------------------------------------------


class Variant:
    """`fixed`: limit target +points (None = no target), stop at -points (None =
    no stop), then the 60-min time stop (if `time_stop`) and 15:15.
    `trail`: +arm_rupees arms a floor at that level; floor trails peak bid -
    trail_rupees and only rises; -stop_points stop; 15:15. Every exit except
    TARGET fills at the bid that crossed it, never at the level."""

    def __init__(self, name: str, spec: Mapping[str, Any], p: Mapping[str, Any], units: int,
                 entry: float, opened: datetime) -> None:
        self.name, self.spec, self.p, self.units = name, dict(spec), p, units
        self.entry, self.opened = entry, opened
        self.exit: float | None = None
        self.reason: str | None = None
        sp = spec["stop_points"]
        self.stop = None if sp is None else round(entry - sp, 2)
        if spec["kind"] == "fixed":
            tp = spec["target_points"]
            self.target = None if tp is None else round(entry + tp, 2)
        else:
            self.target = round(entry + spec["arm_rupees"] / units, 2)
        self.armed = False
        self.peak: float | None = None
        self.floor: float | None = None

    @property
    def closed(self) -> bool:
        return self.reason is not None  # UNRESOLVED closes with no exit price

    def on_quote(self, now: datetime, bid: float) -> bool:
        if self.closed:
            return False
        if self.spec["kind"] == "fixed":
            if self.target is not None and bid >= self.target:
                return self._close(self.target, "TARGET")
            if self.stop is not None and bid <= self.stop:
                return self._close(bid, "SL")
            if self.spec["time_stop"] and now - self.opened >= timedelta(minutes=self.p["max_hold_min"]):
                return self._close(bid, "TIME")
            if now.time() >= self.p["force_exit"]:
                return self._close(bid, "EOD")
            return False
        gap = self.spec["trail_rupees"] / self.units
        if now.time() >= self.p["force_exit"]:
            return self._close(bid, "EOD")
        if self.armed:
            assert self.peak is not None and self.floor is not None
            if bid > self.peak:
                self.peak = bid
                self.floor = max(self.floor, round(bid - gap, 2))
            if bid <= self.floor:
                return self._close(bid, "TRAIL")
            return False
        if self.stop is not None and bid <= self.stop:
            return self._close(bid, "SL")
        if self.target is not None and bid >= self.target:
            self.armed, self.peak = True, bid
            self.floor = max(self.target, round(bid - gap, 2))
        return False

    def _close(self, px: float, reason: str) -> bool:
        self.exit, self.reason = px, reason
        return True

    @property
    def gross_pts(self) -> float | None:
        return None if self.exit is None else round(self.exit - self.entry, 2)

    def to_state(self) -> dict[str, Any]:
        return {"name": self.name, "entry": self.entry, "opened": self.opened.isoformat(), "exit": self.exit,
                "reason": self.reason, "target": self.target, "stop": self.stop, "armed": self.armed,
                "peak": self.peak, "floor": self.floor}

    @classmethod
    def from_state(cls, spec: Mapping[str, Any], p: Mapping[str, Any], units: int,
                   st: Mapping[str, Any]) -> Variant:
        v = cls(st["name"], spec, p, units, st["entry"], datetime.fromisoformat(st["opened"]))
        for k in ("exit", "reason", "target", "stop", "armed", "peak", "floor"):
            setattr(v, k, st[k])
        return v
