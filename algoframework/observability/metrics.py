"""Latency histograms and counters.

PLAN.md Phase 5: "Latency histograms: tick->decision, decision->order,
order->ack." WORKFLOW.md section 6 measured the budget -- network 25-80 ms,
Python under 1 ms -- and these are what tell you when that stops being true.

Deliberately in-process and dependency-free: a metrics backend is a network
call, and the one thing that must never be on the hot path is a network call
(WORKFLOW.md section 6, item 3).
"""

from __future__ import annotations

from dataclasses import dataclass, field

#: Milliseconds. Chosen around the measured budget rather than round numbers:
#: the interesting question is "did compute stay under 1 ms" and "did the round
#: trip stay under 100 ms", so the buckets cluster there.
DEFAULT_BUCKETS_MS: tuple[float, ...] = (0.1, 0.5, 1, 5, 10, 25, 50, 100, 250, 500, 1000)


@dataclass
class Histogram:
    """Bucketed latency. Keeps count, sum and max so p-values are recoverable."""

    name: str
    buckets_ms: tuple[float, ...] = DEFAULT_BUCKETS_MS
    counts: list[int] = field(default_factory=list)
    total: int = 0
    sum_ms: float = 0.0
    max_ms: float = 0.0

    def __post_init__(self) -> None:
        if not self.counts:
            self.counts = [0] * (len(self.buckets_ms) + 1)

    def observe(self, ms: float) -> None:
        self.total += 1
        self.sum_ms += ms
        self.max_ms = max(self.max_ms, ms)
        for i, edge in enumerate(self.buckets_ms):
            if ms <= edge:
                self.counts[i] += 1
                return
        self.counts[-1] += 1  # overflow

    @property
    def mean_ms(self) -> float | None:
        """None, not 0.0, when nothing was observed (GUARDRAILS.md I4)."""
        if self.total == 0:
            return None
        return self.sum_ms / self.total

    def quantile(self, q: float) -> float | None:
        """Upper bucket edge containing the q-th percentile.

        Bucketed, so this is an upper bound rather than an exact value -- which
        is the honest thing a histogram can say, and enough to answer "is
        tick->decision still under a millisecond".
        """
        if self.total == 0:
            return None
        target = q * self.total
        seen = 0
        for i, edge in enumerate(self.buckets_ms):
            seen += self.counts[i]
            if seen >= target:
                return edge
        return float("inf")

    def snapshot(self) -> dict[str, float | int | None]:
        return {
            "count": self.total,
            "mean_ms": self.mean_ms,
            "max_ms": self.max_ms,
            "p50_ms": self.quantile(0.50),
            "p95_ms": self.quantile(0.95),
            "p99_ms": self.quantile(0.99),
        }


class Metrics:
    """Named histograms and counters for one session."""

    def __init__(self) -> None:
        self._histograms: dict[str, Histogram] = {}
        self._counters: dict[str, int] = {}

    def histogram(self, name: str) -> Histogram:
        if name not in self._histograms:
            self._histograms[name] = Histogram(name)
        return self._histograms[name]

    def observe(self, name: str, ms: float) -> None:
        self.histogram(name).observe(ms)

    def increment(self, name: str, by: int = 1) -> None:
        # An unseen counter starts at zero because zero is the true count, not
        # a stand-in for an unknown one. Written out rather than `.get(name, 0)`
        # so the distinction is visible where I4 would otherwise flag it.
        if name not in self._counters:
            self._counters[name] = 0
        self._counters[name] += by

    def counter(self, name: str) -> int:
        """Count so far. Zero means "nothing counted", which is a real answer."""
        if name not in self._counters:
            return 0
        return self._counters[name]

    def snapshot(self) -> dict[str, object]:
        return {
            "latency": {n: h.snapshot() for n, h in sorted(self._histograms.items())},
            "counters": dict(sorted(self._counters.items())),
        }
