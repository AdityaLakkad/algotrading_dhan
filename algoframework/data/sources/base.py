"""DataSource protocol and honest capability declaration.

ARCHITECTURE.md section 4. "Honestly declared" is the operative phrase: a source
that claims a field it cannot deliver defeats the entire capability contract,
and the failure is silent -- the strategy runs on a value that was never there.

So each source declares its fields from what a REAL payload contains
(WORKFLOW.md section 1), and `tests/unit/test_source_capabilities.py` asserts
the declaration against the saved fixture rather than against the docstring.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Protocol, runtime_checkable

from algoframework.core.contracts import Candle, SourceCapabilities
from algoframework.data.normalize import NormalizedChain


@runtime_checkable
class DataSource(Protocol):
    """Anything that can supply market data.

    Deliberately narrow. Phase 1 has two implementations (REST, WS) and one stub
    (replay); WORKFLOW.md section 5 says not to generalise before the third real
    instance, and the replay stub does not count -- it exists to hold the seam
    open (ARCHITECTURE.md section 7), not to be a second opinion about shape.
    """

    name: str

    def capabilities(self) -> SourceCapabilities: ...


@runtime_checkable
class ChainSource(DataSource, Protocol):
    def expiries(self, underlying: str) -> tuple[date, ...]: ...

    def chain(self, underlying: str, expiry: date) -> NormalizedChain: ...


@runtime_checkable
class CandleSource(DataSource, Protocol):
    def candles(
        self,
        security_id: str,
        *,
        segment: str,
        instrument: str,
        interval: str,
        start: date,
        end: date,
    ) -> tuple[Candle, ...]: ...


@runtime_checkable
class TickSource(DataSource, Protocol):
    def subscribe(self, security_ids: tuple[str, ...], *, segment: str) -> None: ...

    def last_tick_at(self) -> datetime | None: ...
