"""Replay adapter -- INTERFACE STUB ONLY.

PLAN.md Phase 1 task 8; ARCHITECTURE.md section 7. The backtest engine is
deferred to v2, but this seam exists in v1 so adding it later is a new file
rather than a rewrite. Every method raises.

The stub is doing real work already, despite being empty: it forces the
`DataSource` protocol to be shaped by something other than the live Dhan
adapter. An interface with exactly one implementation is not an interface, it
is that implementation with extra steps -- and by the time a second one arrives
the shape has usually calcified around the first.

`SimClock` (built in Phase 0) is the other half of the seam: a replay source
paired with a simulated clock is the whole backtest substrate, and the
`snapshots` table (Phase 0 schema) is what it will read.
"""

from __future__ import annotations

from datetime import date, datetime

from algoframework.core.contracts import Availability, Candle, SourceCapabilities
from algoframework.data.normalize import NormalizedChain

_NOT_IMPLEMENTED = (
    "ReplayAdapter is a v1 seam, not an implementation. The backtest engine is "
    "deferred to v2 (PLAN.md SCOPE). Persisted snapshots are the intended "
    "substrate -- see ARCHITECTURE.md section 6."
)


class ReplayAdapter:
    """Reads persisted snapshots instead of a live feed. Not implemented in v1."""

    name = "replay"

    def __init__(self, *args: object, **kwargs: object) -> None:
        raise NotImplementedError(_NOT_IMPLEMENTED)

    def capabilities(self) -> SourceCapabilities:
        raise NotImplementedError(_NOT_IMPLEMENTED)

    def expiries(self, underlying: str) -> tuple[date, ...]:
        raise NotImplementedError(_NOT_IMPLEMENTED)

    def chain(self, underlying: str, expiry: date) -> NormalizedChain:
        raise NotImplementedError(_NOT_IMPLEMENTED)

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
        raise NotImplementedError(_NOT_IMPLEMENTED)

    def subscribe(self, security_ids: tuple[str, ...], *, segment: str) -> None:
        raise NotImplementedError(_NOT_IMPLEMENTED)

    def last_tick_at(self) -> datetime | None:
        raise NotImplementedError(_NOT_IMPLEMENTED)


#: What a replay source WILL declare once implemented. Kept here so the shape
#: of the eventual declaration is visible now; unused until then.
PLANNED_FIELDS: dict[str, Availability] = {
    "ltp": Availability.AVAILABLE,
    "oi": Availability.AVAILABLE,
    "ts_exchange": Availability.AVAILABLE,
}
