"""Plugin registry and the cleared-modes gate."""

from __future__ import annotations

import pytest

from algoframework.core.errors import DuplicateStrategyError, UnknownStrategyError
from algoframework.core.modes import NO_MODES, Mode, is_cleared, parse_cleared_modes
from algoframework.core.registry import StrategyRegistry


def test_register_and_create() -> None:
    reg = StrategyRegistry()
    reg.register("demo", lambda: "demo-instance")
    assert reg.create("demo") == "demo-instance"
    assert "demo" in reg
    assert reg.names() == ("demo",)


def test_duplicate_registration_refuses() -> None:
    reg = StrategyRegistry()
    reg.register("demo", lambda: None)
    with pytest.raises(DuplicateStrategyError):
        reg.register("demo", lambda: None)


def test_unknown_strategy_names_what_is_registered() -> None:
    reg = StrategyRegistry()
    reg.register("demo", lambda: None)
    with pytest.raises(UnknownStrategyError, match="demo"):
        reg.create("nope")


def test_factory_is_called_per_create() -> None:
    """Fresh state per session; a shared instance would leak across sessions."""
    reg = StrategyRegistry()
    reg.register("demo", lambda: object())
    assert reg.create("demo") is not reg.create("demo")


def test_empty_cleared_modes_is_the_default() -> None:
    assert parse_cleared_modes(None) == NO_MODES
    assert parse_cleared_modes([]) == NO_MODES
    for mode in Mode:
        assert is_cleared(mode, NO_MODES) is False


def test_unknown_mode_name_raises_rather_than_being_dropped() -> None:
    """A typo must not look identical to a deliberate lockout."""
    with pytest.raises(ValueError, match="unknown mode"):
        parse_cleared_modes(["liv"])


def test_parse_is_case_and_whitespace_tolerant() -> None:
    assert parse_cleared_modes([" Paper ", "LIVE"]) == frozenset({Mode.PAPER, Mode.LIVE})
