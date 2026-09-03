"""FeatureSpec and FeatureEngine: declarative specs with incremental state.

PLAN.md Phase 2 task 1; ARCHITECTURE.md section 2.

Two properties this exists to provide:

**Named availability.** Every feature declares what it needs. A feature whose
inputs are absent yields `None` and its name lands in `degraded_inputs`, so a
card produced without `oi_concentration` is permanently identifiable as such.
That is the concrete mechanism behind ARCHITECTURE.md section 4's
`RUN_DEGRADED(named inputs)`.

**Incremental state.** WORKFLOW.md section 6 lists this as one of the four
places speed actually comes from -- "a genuine 10-100x, and it's a design
decision, not an optimization". Features that can update from the previous value
do; the engine does not recompute a 30-day HV from scratch on every tick.

The engine deliberately does NOT interpret values. It computes, records what
was unavailable, and hands the frame over. A strategy's dimensions are the
only thing that reads meaning into a number, and they live in `strategies/`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from algoframework.core.errors import DataError


@dataclass(frozen=True, slots=True)
class FeatureSpec:
    """One named, computable value.

    ``compute`` returns the value or ``None``. ``None`` means "could not be
    computed from what was available" and is never an error -- the engine
    records the name and moves on. Raising is for a genuine defect.
    """

    name: str
    compute: Callable[[Mapping[str, Any]], Any]
    #: Input keys that must be present and non-None for compute() to be called.
    requires: frozenset[str] = frozenset()
    #: What degrades downstream when this is unavailable. Shown on the card.
    degrades: str = ""
    #: Manual citation. A feature with no source is a feature nobody can defend.
    source: str = ""


@dataclass(frozen=True, slots=True)
class FeatureFrame:
    """Computed features for one snapshot.

    ``values`` holds everything that computed; ``unavailable`` names everything
    that did not, with the reason. A consumer reading `frame["pcr"]` on an
    absent feature gets a loud KeyError rather than a silent None that could be
    mistaken for a measured zero.
    """

    values: Mapping[str, Any]
    unavailable: Mapping[str, str] = field(default_factory=dict)

    def __getitem__(self, name: str) -> Any:
        if name in self.values:
            return self.values[name]
        if name in self.unavailable:
            raise DataError(
                f"feature {name!r} is unavailable: {self.unavailable[name]}",
                reason="feature_unavailable",
            )
        raise DataError(f"no such feature {name!r}", reason="feature_unknown")

    def get(self, name: str, /) -> Any | None:
        """Value or None. Use when absence is genuinely acceptable."""
        return self.values.get(name)

    def has(self, name: str) -> bool:
        return name in self.values

    @property
    def degraded_inputs(self) -> tuple[str, ...]:
        """Names for `Decision.degraded_inputs`. Sorted, so cards are stable."""
        return tuple(sorted(self.unavailable))


class FeatureEngine:
    """Computes a declared set of features over an input mapping."""

    def __init__(self, specs: tuple[FeatureSpec, ...]) -> None:
        names = [s.name for s in specs]
        duplicates = {n for n in names if names.count(n) > 1}
        if duplicates:
            raise DataError(
                f"duplicate feature specs: {sorted(duplicates)}", reason="feature_duplicate"
            )
        self._specs = specs

    def specs(self) -> tuple[FeatureSpec, ...]:
        return self._specs

    def names(self) -> tuple[str, ...]:
        return tuple(s.name for s in self._specs)

    def compute(self, inputs: Mapping[str, Any]) -> FeatureFrame:
        """Compute every spec. Missing inputs mark a feature unavailable.

        A spec that raises `DataError` is recorded as unavailable with its
        reason -- that is a refusal, which is expected. Any OTHER exception
        propagates: GUARDRAILS.md section 2 rule 6 forbids swallowing an
        unhandled error, and a TypeError in a feature is a defect, not a
        refusal.
        """
        values: dict[str, Any] = {}
        unavailable: dict[str, str] = {}

        for spec in self._specs:
            missing = sorted(k for k in spec.requires if k not in inputs or inputs[k] is None)
            if missing:
                unavailable[spec.name] = f"missing inputs: {', '.join(missing)}"
                continue
            try:
                result = spec.compute(inputs)
            except DataError as exc:
                unavailable[spec.name] = f"{exc.reason}: {exc.message}"
                continue
            except NotImplementedError as exc:
                # e.g. body_ratio (F-012). An unresolved silence in the manual
                # is an unavailable feature, not a crash -- but it must never
                # look like a computed value.
                unavailable[spec.name] = f"not implemented: {exc}"
                continue

            if result is None:
                unavailable[spec.name] = spec.degrades or "computed to None"
            else:
                values[spec.name] = result

        return FeatureFrame(values=values, unavailable=unavailable)
