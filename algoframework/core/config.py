"""Config loading, validation, and the cohort stamp.

GUARDRAILS.md I8: **the config stamp IS the cohort boundary.** Every persisted
row carries ``sha256(resolved_config)[:8]``, and metrics are never pooled across
stamps. That makes the definition of "resolved" load-bearing and effectively
permanent: choosing wrong silently splits or merges cohorts forever.

docs/FINDINGS.md F-061 raised that the manual never defines it. Resolved as
follows, from the documents rather than by preference:

**IN the hash** -- anything that could change what a decision would be:
  * every strategy parameter (``strategies/<name>/params.yaml`` in full);
  * every risk threshold and lock level;
  * OPS limiter settings;
  * ``execution.armed``. the strategy spec is explicit: setting it
    "re-stamps the config -> new cohort". Paper and live evidence are therefore
    never pooled, which is the intended reading of I8.

**OUT of the hash** -- anything operational that cannot change a card:
  * secrets and account identifiers (GUARDRAILS.md section 2 rule 8 -- these
    must not influence a value that is written to every row);
  * host, paths, log level, alert endpoints;
  * **session capital.** PLAN.md Phase 4 says capital "resolves once at session
    start and is stamped INTO the session record" -- a column on ``sessions``,
    not an input to the hash. Risk is expressed as a PERCENTAGE of capital, so
    the percentages are the behaviour and the rupee base is the context. Were
    capital in the hash, every top-up would start a new cohort and Gate-1's
    "50 closed trades on ONE stamp" would become unreachable by construction.

Canonicalisation is JSON with sorted keys and no whitespace, so the stamp is
stable across processes and machines (PLAN.md Phase 0 acceptance).
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from algoframework.core.errors import ConfigError, MissingConfigKeyError
from algoframework.core.modes import Mode, parse_cleared_modes

STAMP_LENGTH = 8


# ---------------------------------------------------------------------------
# Models
#
# Note the two different treatments, which are not inconsistent:
#
#   * SAFETY flags default to the safe state. GUARDRAILS.md section 3: "If a
#     config key is missing, the system must behave as though the answer were
#     'no'." So execution.armed defaults to False.
#   * THRESHOLDS have NO default. GUARDRAILS.md section 3: "Missing config key
#     -> raise. Never silently default a threshold." A missing per-trade risk
#     cap must be a startup failure, not a guess.
# ---------------------------------------------------------------------------


class _Strict(BaseModel):
    """Reject unknown keys. A typo'd threshold must fail, not be ignored."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class OpsLimits(_Strict):
    """SEBI: fewer than 10 orders/second. GUARDRAILS.md section 3 runs at half."""

    per_second: int = Field(..., gt=0, le=10)
    per_minute: int = Field(..., gt=0)
    per_day: int = Field(..., gt=0)

    @field_validator("per_second")
    @classmethod
    def _below_regulatory_ceiling(cls, v: int) -> int:
        if v > 5:
            raise ValueError(
                f"per_second={v} exceeds the configured ceiling of 5 "
                "(GUARDRAILS.md section 3: ceiling is 10, run at half)"
            )
        return v


class AdverseAddsConfig(_Strict):
    """A1 is unresolved; the ruling is deferred. GUARDRAILS.md section 3."""

    enabled: bool = False
    behaviour: str = "rebase_trail_and_sl"


class ExecutionConfig(_Strict):
    #: GUARDRAILS.md section 2 rule 1: never true in a committed config.
    #: This is only one third of the triple gate -- see resolve_armed().
    armed: bool = False
    #: GUARDRAILS.md section 3: PaperBroker is the default broker.
    broker: str = "paper"
    ops: OpsLimits
    adverse_adds: AdverseAddsConfig = AdverseAddsConfig()


class PricingConfig(_Strict):
    """Black-Scholes inputs. PLAN.md Phase 2 / docs/FINDINGS.md **F-013**.

    **Every field is required and has NO default.** These five values are
    specified nowhere -- not in any strategy manual, not in ARCHITECTURE.md, not in
    PLAN.md. GUARDRAILS.md section 5 forbids me resolving a silence, and
    section 3 says a missing threshold must RAISE rather than be quietly
    defaulted. So the operator sets them, they are hashed into the config stamp
    (I8), and changing one starts a new cohort -- which is correct, because
    every one of them moves D1, D6, D10 and AT7.

    The whole section is optional at the AppConfig level: absent means pricing
    is unavailable and `features/pricing.py` refuses to compute. Present means
    all five must be there.
    """

    #: Annualised risk-free rate as a DECIMAL (0.07 = 7%), not a percentage.
    #: Fitting Dhan's own published deltas favoured ~0.07, but their greeks
    #: match no reproducible convention (F-097), so this is the operator's
    #: number, not a fitted one.
    risk_free_rate: float = Field(..., ge=0.0, le=0.5)

    #: Annualised dividend yield of the underlying index, as a DECIMAL.
    #: 0.0 is a legitimate choice; it must still be stated explicitly.
    dividend_yield: float = Field(..., ge=0.0, le=0.5)

    #: "calendar_365" | "calendar_252" | "trading_252".
    #: Calendar/365 fitted Dhan's deltas best; trading/252 was clearly worse.
    day_count: Literal["calendar_365", "calendar_252", "trading_252"]

    #: Local IST time at which options expire, "HH:MM". The market closes 15:30,
    #: but the Dhan scrip master stamps expiry rows 14:30 (F-073) and nothing
    #: says which is authoritative. Matters most on DTE 0, where an hour is a
    #: large fraction of remaining life.
    expiry_time_ist: str = Field(..., pattern=r"^\d{2}:\d{2}$")

    #: Which price the IV solve inverts: "mid" or "ltp".
    #: `ltp` is a stale print and makes IV jump on trades that did not move the
    #: market; `mid` needs a two-sided book and falls back via a named guard.
    iv_price_basis: Literal["mid", "ltp"]

    #: Brent bracket and tolerance for the IV solve (ARCHITECTURE.md section 2).
    #: Bounds are a refusal mechanism: a solve that wants sigma outside them is
    #: reporting bad input, and must return None rather than clamp.
    iv_solver_min: float = Field(..., gt=0.0)
    iv_solver_max: float = Field(..., gt=0.0)
    iv_solver_tolerance: float = Field(..., gt=0.0)

    @field_validator("iv_solver_max")
    @classmethod
    def _bracket_is_ordered(cls, v: float, info: Any) -> float:
        lo = info.data.get("iv_solver_min")
        if lo is not None and v <= lo:
            raise ValueError(f"iv_solver_max ({v}) must exceed iv_solver_min ({lo})")
        return v


class RiskConfig(_Strict):
    """All risk as a PERCENTAGE of session capital. PLAN.md Phase 4.

    No defaults: every one of these is a threshold.
    """

    per_trade_pct: float = Field(..., gt=0)
    soft_lock_pct: float = Field(..., gt=0)
    hard_flat_pct: float = Field(..., gt=0)
    profit_circuit_pct: float = Field(..., gt=0)
    #: PLAN.md Phase 4: "keep absolute -- it's a cost, not a risk".
    net_cost_floor_rupees: float = Field(..., gt=0)
    slippage_halt_bps: float = Field(..., gt=0)
    max_lots: int = Field(..., gt=0)
    live_max_lots: int = Field(..., gt=0)


class SessionConfig(_Strict):
    #: PLAN.md open item 3: empty until the FY27 calendar is loaded, which
    #: leaves the market-gate holiday branch inert. Recorded, not worked around.
    holidays: tuple[str, ...] = ()
    staleness_seconds: int = Field(..., gt=0)


class StrategyConfig(_Strict):
    """Per-strategy framework settings. The strategy's own params are separate."""

    #: GUARDRAILS.md section 3: a strategy runs in NO mode until cleared.
    cleared_modes: tuple[str, ...] = ()
    enabled: bool = False

    def modes(self) -> frozenset[Mode]:
        return parse_cleared_modes(list(self.cleared_modes))


class AppConfig(_Strict):
    """The resolved, validated configuration."""

    execution: ExecutionConfig
    risk: RiskConfig
    session: SessionConfig
    #: Optional at this level, required in full if present. Absent means
    #: features/pricing.py refuses to compute -- see F-013 and require_pricing().
    pricing: PricingConfig | None = None
    strategies: Mapping[str, StrategyConfig] = Field(default_factory=dict)
    #: Items awaiting the operator's sign-off. the strategy spec
    #: [KD-CONFIRM]. PLAN.md Phase 4: "Arming is blocked while any
    #: [KD-CONFIRM] is unresolved." Enforced in resolve_armed().
    kd_confirm_pending: tuple[str, ...] = ()
    #: Opaque per-strategy parameter blocks, hashed into the stamp verbatim.
    #: The framework never interprets these; the strategy does.
    strategy_params: Mapping[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# The stamp
# ---------------------------------------------------------------------------

#: Top-level keys excluded from the stamp. See the module docstring for why.
STAMP_EXCLUDED_KEYS: frozenset[str] = frozenset(
    {"secrets", "host", "paths", "logging", "alerts", "capital"}
)


def _canonical(obj: Any) -> Any:
    """Recursively canonicalise for hashing.

    Mappings become key-sorted dicts; sequences keep their order (order is
    meaningful in a threshold ladder); everything else passes through to the
    JSON encoder, which will refuse anything it cannot represent rather than
    stringifying it into an ambiguous form.
    """
    if isinstance(obj, Mapping):
        return {str(k): _canonical(obj[k]) for k in sorted(obj, key=str)}
    if isinstance(obj, (list, tuple)):
        return [_canonical(v) for v in obj]
    return obj


def stamp_payload(resolved: Mapping[str, Any]) -> str:
    """The exact bytes that get hashed. Exposed so a test can assert on them."""
    stripped = {k: v for k, v in resolved.items() if k not in STAMP_EXCLUDED_KEYS}
    return json.dumps(
        _canonical(stripped),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def compute_stamp(resolved: Mapping[str, Any]) -> str:
    """``sha256(resolved_config)[:8]``.

    Deterministic across processes and machines: JSON with sorted keys, no
    whitespace, ASCII-escaped, and NaN/Infinity refused outright (a float that
    does not round-trip would make the stamp unstable).
    """
    payload = stamp_payload(resolved)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:STAMP_LENGTH]


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise MissingConfigKeyError(f"config file not found: {path}")
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from exc
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ConfigError(f"{path} must contain a mapping at the top level")
    return loaded


@dataclass(frozen=True, slots=True)
class LoadedConfig:
    """A validated config plus the stamp of the bytes it came from.

    The raw resolved mapping is kept alongside the typed model because the
    stamp is computed over the raw form. Recomputing it from the model would
    hash Pydantic's normalisation rather than the operator's file, and the two
    can drift.
    """

    config: AppConfig
    stamp: str
    resolved: Mapping[str, Any]
    sources: tuple[Path, ...]

    def cleared_for(self, strategy: str, mode: Mode) -> bool:
        """Is ``strategy`` cleared to run in ``mode``?

        Unknown strategy -> False. GUARDRAILS.md section 3: a strategy runs in
        no mode until explicitly cleared, and an absent block is not a
        clearance.
        """
        block = self.config.strategies.get(strategy)
        if block is None:
            return False
        return mode in block.modes()


def load_config(
    framework_path: Path | str,
    *,
    strategy_params: Mapping[str, Path | str] | None = None,
) -> LoadedConfig:
    """Load, validate and stamp.

    ``strategy_params`` maps a strategy name to its ``params.yaml``. Those files
    are loaded verbatim into ``strategy_params`` and hashed into the stamp --
    they hold "every threshold" (ARCHITECTURE.md section 2), so a changed band
    edge must produce a new cohort.
    """
    framework_path = Path(framework_path)
    sources: list[Path] = [framework_path]
    resolved: dict[str, Any] = _read_yaml(framework_path)

    params_block: dict[str, Any] = {}
    for name, path in (strategy_params or {}).items():
        path = Path(path)
        sources.append(path)
        params_block[name] = _read_yaml(path)
    if params_block:
        resolved["strategy_params"] = params_block

    try:
        config = AppConfig.model_validate(resolved)
    except Exception as exc:  # pydantic.ValidationError; re-raised as ours
        raise ConfigError(f"config validation failed: {exc}") from exc

    return LoadedConfig(
        config=config,
        stamp=compute_stamp(resolved),
        resolved=resolved,
        sources=tuple(sources),
    )


# ---------------------------------------------------------------------------
# The triple arming gate
# ---------------------------------------------------------------------------

ARM_ENV_VAR = "ALGOFRAMEWORK_EXECUTION_ARMED"


def resolve_armed(
    config: AppConfig, *, cli_armed: bool, env: Mapping[str, str] | None = None
) -> bool:
    """Config AND env AND CLI. All three, always.

    GUARDRAILS.md section 2 rule 2 forbids any default, env var or CLI flag that
    bypasses this. There is deliberately no ``force``, no ``skip_checks`` and no
    single-flag shortcut: the only way to arm is to satisfy three independent
    gates in three different places, which is what makes arming an operator
    action rather than a code change.

    Additionally refuses while any ``[KD-CONFIRM]`` item is unresolved
    (PLAN.md Phase 4: "Arming is blocked while any [KD-CONFIRM] is
    unresolved"). At the time of writing that includes the hard-flat and
    profit-circuit percentages, which PLAN.md flags as severe and unreachable
    respectively at this capital.
    """
    if env is None:
        env = os.environ

    if not config.execution.armed:
        return False
    if env.get(ARM_ENV_VAR) != "1":
        return False
    if not cli_armed:
        return False

    if config.kd_confirm_pending:
        raise ConfigError(
            "refusing to arm: unresolved [KD-CONFIRM] items "
            f"{list(config.kd_confirm_pending)} (PLAN.md Phase 4)",
            reason="arming_blocked_kd_confirm",
        )
    return True


def require_pricing(config: AppConfig) -> PricingConfig:
    """Return the pricing config, or refuse with an actionable message.

    `features/pricing.py` calls this instead of reading `config.pricing`
    directly, so that "the operator has not ruled yet" produces one specific,
    greppable error rather than an AttributeError or -- far worse -- a silently
    assumed default. GUARDRAILS.md section 0: a wrong number is worse than no
    number.
    """
    if config.pricing is None:
        raise MissingConfigKeyError(
            "pricing is not configured, so IV and greeks cannot be computed. "
            "The Black-Scholes inputs (risk_free_rate, dividend_yield, day_count, "
            "expiry_time_ist, iv_price_basis, solver bounds) are specified in no "
            "project document -- see docs/FINDINGS.md F-013. Uncomment and fill "
            "the `pricing:` block in config/framework.yaml. Note this changes the "
            "config stamp and therefore starts a new cohort (GUARDRAILS.md I8).",
        )
    return config.pricing
