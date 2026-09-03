"""Snapshot age gate.

the strategy spec: snapshot age > 300 s -> **stale**, refused,
"checked again *after* the pull".

That parenthetical is the whole design. Checking before the pull tells you the
age of data you are about to replace; checking after tells you the age of the
data you are about to *trade on*. A pull that takes 40 s because the broker is
struggling produces a snapshot that was fresh when you asked and stale when it
arrived, and only the post-pull check sees it.

ARCHITECTURE.md section 5.2: two sources with different cadences are merged, so
the gate applies to the **oldest** component, not to the snapshot as a whole.
A sub-second WS tick does not make a 4-minute-old chain fresh.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from algoframework.core.clock import Clock
from algoframework.core.contracts import MarketMode
from algoframework.core.errors import StaleSnapshotError

#: the strategy spec. Config key `session.staleness_seconds`.
DEFAULT_MAX_AGE = timedelta(seconds=300)


@dataclass(frozen=True, slots=True)
class ComponentAge:
    """How old one piece of a snapshot is, and how we know."""

    name: str
    ts: datetime
    #: False when the source provides no exchange timestamp and this is a
    #: RECEIVE time. The Dhan chain has no timestamp at all (FINDINGS.md F-084),
    #: so its age measures our own poller, not the broker's freshness.
    is_exchange_time: bool

    def age(self, now: datetime) -> timedelta:
        return now - self.ts


@dataclass(frozen=True, slots=True)
class StalenessVerdict:
    fresh: bool
    oldest: ComponentAge | None
    age_seconds: float
    max_age_seconds: float
    #: Components whose age is a receive time rather than an exchange time.
    #: Named on the card so a decision made on unverifiable freshness is
    #: identifiable afterwards.
    unverifiable: tuple[str, ...]

    @property
    def market_mode(self) -> MarketMode:
        return MarketMode.NORMAL if self.fresh else MarketMode.STALE


def evaluate(
    components: tuple[ComponentAge, ...],
    *,
    clock: Clock,
    max_age: timedelta = DEFAULT_MAX_AGE,
) -> StalenessVerdict:
    """Age the snapshot by its oldest component.

    An empty component list is stale, not fresh. "We measured nothing" must
    never read as "everything is current" (GUARDRAILS.md section 0).
    """
    now = clock.now()
    if not components:
        return StalenessVerdict(
            fresh=False,
            oldest=None,
            age_seconds=float("inf"),
            max_age_seconds=max_age.total_seconds(),
            unverifiable=(),
        )

    oldest = max(components, key=lambda c: c.age(now))
    age = oldest.age(now).total_seconds()
    return StalenessVerdict(
        fresh=age <= max_age.total_seconds(),
        oldest=oldest,
        age_seconds=age,
        max_age_seconds=max_age.total_seconds(),
        unverifiable=tuple(c.name for c in components if not c.is_exchange_time),
    )


def assert_fresh(
    components: tuple[ComponentAge, ...],
    *,
    clock: Clock,
    max_age: timedelta = DEFAULT_MAX_AGE,
) -> StalenessVerdict:
    """Refuse a stale snapshot, naming which component is old."""
    verdict = evaluate(components, clock=clock, max_age=max_age)
    if not verdict.fresh:
        which = verdict.oldest.name if verdict.oldest else "<no components>"
        raise StaleSnapshotError(
            f"snapshot component {which!r} is {verdict.age_seconds:.1f}s old "
            f"(limit {verdict.max_age_seconds:.0f}s)"
        )
    return verdict
