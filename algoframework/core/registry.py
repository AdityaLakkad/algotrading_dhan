"""Strategy plugin discovery and registration.

ARCHITECTURE.md section 2. Kept deliberately small: WORKFLOW.md section 5 says
not to abstract before the third instance, and there is currently one strategy.
This is the plugin *seam* (ARCHITECTURE.md section 7), not a plugin framework.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from typing import TypeVar

from algoframework.core.errors import DuplicateStrategyError, UnknownStrategyError

T = TypeVar("T")


class StrategyRegistry:
    """Name -> strategy factory.

    Registration is explicit. There is no import-time scanning of the
    filesystem, because a strategy that registers itself as a side effect of
    being imported is a strategy that can be enabled by an unrelated refactor.
    """

    def __init__(self) -> None:
        self._factories: dict[str, Callable[[], object]] = {}

    def register(self, name: str, factory: Callable[[], object]) -> None:
        key = name.strip().lower()
        if not key:
            raise ValueError("strategy name cannot be empty")
        if key in self._factories:
            raise DuplicateStrategyError(f"strategy {name!r} is already registered")
        self._factories[key] = factory

    def create(self, name: str) -> object:
        key = name.strip().lower()
        if key not in self._factories:
            known = sorted(self._factories) or ["<none registered>"]
            raise UnknownStrategyError(f"unknown strategy {name!r}; registered: {known}")
        return self._factories[key]()

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._factories))

    def __contains__(self, name: str) -> bool:
        return name.strip().lower() in self._factories

    def __len__(self) -> int:
        return len(self._factories)

    def __iter__(self) -> Iterator[str]:
        return iter(sorted(self._factories))

    def snapshot(self) -> Mapping[str, Callable[[], object]]:
        return dict(self._factories)


#: The process-wide registry. Strategies register into this at wiring time,
#: never at import time.
REGISTRY = StrategyRegistry()
