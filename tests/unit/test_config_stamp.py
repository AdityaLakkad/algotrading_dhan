"""I8 -- the config stamp is the cohort boundary."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from algoframework.core.config import (
    STAMP_EXCLUDED_KEYS,
    compute_stamp,
    load_config,
)
from algoframework.core.errors import ConfigError, MissingConfigKeyError
from algoframework.core.modes import Mode

FRAMEWORK = Path("config/framework.yaml")


def test_stamp_is_stable_across_processes(repo_root: Path) -> None:
    """PLAN.md Phase 0 acceptance: same params -> same stamp across processes."""
    in_process = load_config(repo_root / FRAMEWORK).stamp
    out = subprocess.run(
        [
            sys.executable,
            "-c",
            "from algoframework.core.config import load_config;"
            f"print(load_config(r'{repo_root / FRAMEWORK}').stamp)",
        ],
        capture_output=True,
        text=True,
        cwd=repo_root,
        check=True,
    )
    assert out.stdout.strip() == in_process


def test_one_changed_byte_changes_the_stamp() -> None:
    """PLAN.md Phase 0 acceptance: one changed byte -> different stamp."""
    base = {"risk": {"per_trade_pct": 2.5}}
    nudged = {"risk": {"per_trade_pct": 2.6}}
    assert compute_stamp(base) != compute_stamp(nudged)


def test_stamp_ignores_key_order_but_not_values() -> None:
    """Cohort identity is about content, not about how the file was written."""
    a = {"risk": {"a": 1, "b": 2}, "session": {"c": 3}}
    b = {"session": {"c": 3}, "risk": {"b": 2, "a": 1}}
    assert compute_stamp(a) == compute_stamp(b)


def test_stamp_ignores_operational_keys_but_includes_armed() -> None:
    """FINDINGS.md F-061: what is and is not in the cohort boundary.

    Secrets and capital must not shift the stamp; arming must.
    """
    base = {"execution": {"armed": False}, "risk": {"per_trade_pct": 2.5}}

    with_secret = {**base, "secrets": {"token": "abc"}}
    with_capital = {**base, "capital": 200000}
    assert compute_stamp(base) == compute_stamp(with_secret)
    assert compute_stamp(base) == compute_stamp(with_capital)

    armed = {"execution": {"armed": True}, "risk": {"per_trade_pct": 2.5}}
    # the strategy spec: arming re-stamps the config -> new cohort.
    assert compute_stamp(base) != compute_stamp(armed)


def test_excluded_keys_are_declared_not_incidental() -> None:
    assert "secrets" in STAMP_EXCLUDED_KEYS
    assert "capital" in STAMP_EXCLUDED_KEYS
    assert "execution" not in STAMP_EXCLUDED_KEYS


def test_missing_threshold_raises_rather_than_defaulting(tmp_path: Path) -> None:
    """GUARDRAILS.md section 3: missing config key -> RAISE."""
    partial = tmp_path / "c.yaml"
    partial.write_text(
        "execution:\n"
        "  ops: {per_second: 5, per_minute: 250, per_day: 7000}\n"
        "session: {staleness_seconds: 300}\n"
        # risk: entirely absent
    )
    with pytest.raises(ConfigError):
        load_config(partial)


def test_unknown_config_key_raises(tmp_path: Path, repo_root: Path) -> None:
    """A typo'd threshold must fail, not be silently ignored."""
    text = (repo_root / FRAMEWORK).read_text().replace("per_trade_pct:", "per_trade_pctt:")
    bad = tmp_path / "c.yaml"
    bad.write_text(text)
    with pytest.raises(ConfigError):
        load_config(bad)


def test_ops_limiter_cannot_be_configured_above_five(tmp_path: Path, repo_root: Path) -> None:
    """GUARDRAILS.md section 3: ceiling is 10, run at half."""
    text = (repo_root / FRAMEWORK).read_text().replace("per_second: 5", "per_second: 9")
    bad = tmp_path / "c.yaml"
    bad.write_text(text)
    with pytest.raises(ConfigError):
        load_config(bad)


def test_strategy_is_cleared_for_no_mode_by_default(repo_root: Path) -> None:
    """GUARDRAILS.md section 3: a strategy runs in no mode until cleared."""
    lc = load_config(repo_root / FRAMEWORK)
    for mode in Mode:
        assert lc.cleared_for("example", mode) is False
    assert lc.cleared_for("does_not_exist", Mode.PAPER) is False


# --- pricing config: F-013, stamped with no defaults ---------------------


def test_pricing_is_absent_by_default_and_refuses(repo_root: Path) -> None:
    """F-013: the BSM inputs are specified nowhere, so nothing may assume them.

    While `pricing:` is absent, features/pricing.py must REFUSE rather than
    compute on a guessed r. GUARDRAILS.md section 0: a wrong number is worse
    than no number.
    """
    from algoframework.core.config import require_pricing

    lc = load_config(repo_root / FRAMEWORK)
    assert lc.config.pricing is None
    with pytest.raises(MissingConfigKeyError, match="F-013"):
        require_pricing(lc.config)


def _pricing_yaml(**overrides: object) -> str:
    values: dict[str, object] = {
        "risk_free_rate": 0.07,
        "dividend_yield": 0.0,
        "day_count": "calendar_365",
        "expiry_time_ist": '"15:30"',
        "iv_price_basis": "mid",
        "iv_solver_min": 0.0001,
        "iv_solver_max": 5.0,
        "iv_solver_tolerance": 1e-8,
    }
    values.update(overrides)
    body = "\n".join(f"  {k}: {v}" for k, v in values.items())
    return f"\npricing:\n{body}\n"


def test_pricing_loads_when_fully_specified(tmp_path: Path, repo_root: Path) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text((repo_root / FRAMEWORK).read_text() + _pricing_yaml())
    lc = load_config(cfg)
    assert lc.config.pricing is not None
    assert lc.config.pricing.risk_free_rate == 0.07
    assert lc.config.pricing.day_count == "calendar_365"


@pytest.mark.parametrize(
    "missing",
    ["risk_free_rate", "dividend_yield", "day_count", "expiry_time_ist", "iv_price_basis"],
)
def test_every_pricing_field_is_required(tmp_path: Path, repo_root: Path, missing: str) -> None:
    """No partial pricing config. All five, or none."""
    lines = [ln for ln in _pricing_yaml().splitlines() if not ln.strip().startswith(f"{missing}:")]
    cfg = tmp_path / "c.yaml"
    cfg.write_text((repo_root / FRAMEWORK).read_text() + "\n".join(lines) + "\n")
    with pytest.raises(ConfigError):
        load_config(cfg)


def test_pricing_changes_the_config_stamp(tmp_path: Path, repo_root: Path) -> None:
    """GUARDRAILS.md I8: these values move D1/D6/D10/AT7, so a change to any of
    them must start a new cohort rather than silently pooling evidence."""
    base = (repo_root / FRAMEWORK).read_text()
    a = tmp_path / "a.yaml"
    a.write_text(base + _pricing_yaml())
    b = tmp_path / "b.yaml"
    b.write_text(base + _pricing_yaml(risk_free_rate=0.065))
    assert load_config(a).stamp != load_config(b).stamp
    assert load_config(a).stamp != load_config(repo_root / FRAMEWORK).stamp


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("day_count", "actual_360"),  # not one of the three allowed
        ("iv_price_basis", "close"),  # not mid | ltp
        ("expiry_time_ist", '"3:30 pm"'),  # must be HH:MM
        ("risk_free_rate", -0.01),  # negative rate
    ],
)
def test_invalid_pricing_values_are_refused(
    tmp_path: Path, repo_root: Path, field: str, bad: object
) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text((repo_root / FRAMEWORK).read_text() + _pricing_yaml(**{field: bad}))
    with pytest.raises(ConfigError):
        load_config(cfg)


def test_solver_bracket_must_be_ordered(tmp_path: Path, repo_root: Path) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text(
        (repo_root / FRAMEWORK).read_text() + _pricing_yaml(iv_solver_min=5.0, iv_solver_max=0.1)
    )
    with pytest.raises(ConfigError, match="must exceed"):
        load_config(cfg)
