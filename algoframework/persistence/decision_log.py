"""Cards and snapshots. The replay substrate.

ARCHITECTURE.md section 6: "**snapshots + decisions together are why the future
backtester can replay live evidence.** Without both, the first six months of
live decisions become unverifiable."

GUARDRAILS.md **I7**: every card is persisted, including SKIP and SIT_OUT, and
including under every lock state. A locked session is still generating evidence.

Both tables are append-only, enforced by database trigger. Corrections are new
rows (section 2 rule 9).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import zlib
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
from typing import Any

from algoframework.core.contracts import Decision, Snapshot


def _encode(value: Any) -> Any:
    """JSON-safe encoding that never silently drops information."""
    if isinstance(value, datetime | date):
        return value.isoformat()
    if is_dataclass(value) and not isinstance(value, type):
        return {k: _encode(v) for k, v in asdict(value).items()}
    if isinstance(value, dict):
        return {str(k): _encode(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_encode(v) for v in value]
    if hasattr(value, "value") and hasattr(value, "name"):  # Enum
        return value.value
    return value


def serialise_snapshot(snap: Snapshot) -> tuple[bytes, str]:
    """Compress a snapshot and return (payload, sha256).

    Compressed because the chain is ~200 legs and a session takes hundreds of
    snapshots; ARCHITECTURE.md section 6 puts the yearly volume at "a few GB",
    and that estimate assumes this. The hash makes tampering or corruption
    detectable independently of the audit chain.
    """
    body = {
        "underlying": snap.underlying,
        "spot": snap.spot,
        "vix": snap.vix,
        "market_mode": snap.market_mode.value,
        "ts": snap.ts.isoformat(),
        "chain": {f"{strike}|{opt}": _encode(quote) for (strike, opt), quote in snap.chain.items()},
        "candles": {tf: [_encode(c) for c in bars] for tf, bars in snap.candles.items()},
    }
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return zlib.compress(raw, 6), hashlib.sha256(raw).hexdigest()


class DecisionLog:
    """Writes snapshots and decision cards. Append-only."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def persist_snapshot(
        self, snap: Snapshot, *, snapshot_id: str, session_id: str, config_stamp: str
    ) -> str:
        payload, digest = serialise_snapshot(snap)
        self._conn.execute(
            "INSERT INTO snapshots (snapshot_id, session_id, config_stamp, ts, underlying,"
            " spot, vix, market_mode, payload, payload_sha256, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                snapshot_id,
                session_id,
                config_stamp,
                snap.ts.isoformat(),
                snap.underlying,
                snap.spot,
                snap.vix,
                snap.market_mode.value,
                payload,
                digest,
                snap.ts.isoformat(),
            ),
        )
        return snapshot_id

    def persist_decision(
        self,
        decision: Decision,
        *,
        decision_id: str,
        session_id: str,
        snapshot_id: str,
        ts: datetime,
    ) -> str:
        """Persist a card. Called for EVERY verdict, including SKIP.

        The dimension columns are read out of `reasoning` if the strategy put
        them there, and left NULL otherwise. The framework does not require a
        strategy to produce a fixed set of dimensions -- that is one strategy's shape, not the
        framework's -- but it stores them when present so Gate-1's per-dimension
        correlation is a query rather than a JSON parse.
        """
        reasoning = dict(decision.reasoning)
        dims = [reasoning.get(f"d{i}") for i in range(1, 13)]
        instrument = decision.instrument

        self._conn.execute(
            "INSERT INTO decisions (decision_id, session_id, snapshot_id, config_stamp, ts,"
            " verdict, side, security_id, strike, size_lots, live_eligible,"
            " d1,d2,d3,d4,d5,d6,d7,d8,d9,d10,d11,d12,"
            " raw_score, cluster_discount, adj_score, tier, live_min, shadow_weighted,"
            " regime, regime_shadow_intraday, risk_flags, traps_fired, skip_reasons,"
            " degraded_inputs, reasoning, t1, t2, t3, backup_sl, r, spot_sl,"
            " target_method, created_at)"
            " VALUES (" + ",".join("?" * 44) + ")",
            (
                decision_id,
                session_id,
                snapshot_id,
                decision.config_stamp,
                ts.isoformat(),
                decision.verdict.value,
                decision.side.value if decision.side else None,
                instrument.security_id if instrument else None,
                instrument.strike if instrument else None,
                decision.size_lots,
                int(decision.live_eligible),
                *dims,
                reasoning.get("raw_score"),
                reasoning.get("cluster_discount"),
                reasoning.get("adj_score"),
                reasoning.get("tier"),
                reasoning.get("live_min"),
                reasoning.get("shadow_weighted"),
                reasoning.get("regime"),
                reasoning.get("regime_shadow_intraday"),
                json.dumps(_encode(reasoning.get("risk_flags", []))),
                json.dumps(_encode(reasoning.get("traps_fired", []))),
                json.dumps(_encode(reasoning.get("skip_reasons", []))),
                json.dumps(list(decision.degraded_inputs)),
                json.dumps(_encode(reasoning), sort_keys=True),
                decision.exit_plan.t1 if decision.exit_plan else None,
                decision.exit_plan.t2 if decision.exit_plan else None,
                decision.exit_plan.t3 if decision.exit_plan else None,
                decision.exit_plan.backup_sl if decision.exit_plan else None,
                decision.exit_plan.r if decision.exit_plan else None,
                decision.exit_plan.spot_sl if decision.exit_plan else None,
                decision.exit_plan.method if decision.exit_plan else None,
                ts.isoformat(),
            ),
        )
        return decision_id

    def count(self, session_id: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM decisions WHERE session_id = ?", (session_id,)
        ).fetchone()
        return int(row[0])

    def verdict_counts(self, session_id: str) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT verdict, COUNT(*) FROM decisions WHERE session_id = ? GROUP BY verdict",
            (session_id,),
        ).fetchall()
        return {str(v): int(n) for v, n in rows}
