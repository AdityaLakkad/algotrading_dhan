"""Typed exceptions. Every refusal carries a reason code.

WORKFLOW.md section 7: "Log every refusal with a reason code, not a generic
message." GUARDRAILS.md section 2 rule 6 bans catching a broad ``Exception``
and continuing, which is only workable if the specific types exist to be
caught. This module is that vocabulary.

A reason code is a stable, greppable, lowercase identifier. It goes in the log
and in the persisted row. It is part of the operator interface: renaming one
breaks a runbook, so treat the strings as an API.
"""

from __future__ import annotations


class AlgoFrameworkError(Exception):
    """Root of every error this framework raises deliberately.

    Carries a ``reason`` code so a caller can branch on the cause without
    parsing a message, and so the log line is machine-queryable.
    """

    reason: str = "unspecified"

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        if reason is not None:
            self.reason = reason

    def __str__(self) -> str:
        return f"[{self.reason}] {self.message}"


# --- configuration -------------------------------------------------------


class ConfigError(AlgoFrameworkError):
    reason = "config_invalid"


class MissingConfigKeyError(ConfigError):
    """A required key is absent.

    GUARDRAILS.md section 3: a missing config key must RAISE. Never silently
    default a threshold.
    """

    reason = "config_key_missing"


class ConfigStampMismatchError(ConfigError):
    """The running config does not match the stamp a persisted artifact carries.

    GUARDRAILS.md I8: the stamp is the cohort boundary.
    """

    reason = "config_stamp_mismatch"


# --- data ----------------------------------------------------------------


class DataError(AlgoFrameworkError):
    reason = "data_invalid"


class UnavailableFieldError(DataError):
    """A required field is None because the source cannot provide it.

    GUARDRAILS.md I4 and the prime directive: this propagates to a refusal. It
    is never coerced to 0.0.
    """

    reason = "field_unavailable"


class StaleSnapshotError(DataError):
    reason = "snapshot_stale"


class ScripMasterError(DataError):
    reason = "scripmaster_unresolved"


class InstrumentNotFoundError(ScripMasterError):
    reason = "instrument_not_found"


# --- capability ----------------------------------------------------------


class CapabilityRefusedError(AlgoFrameworkError):
    """A strategy cannot run against this source in this mode.

    ARCHITECTURE.md section 4: refusals are specific. The message names the
    strategy, the mode, the source and the missing feature.
    """

    reason = "capability_refused"


# --- registry ------------------------------------------------------------


class RegistryError(AlgoFrameworkError):
    reason = "registry_invalid"


class DuplicateStrategyError(RegistryError):
    reason = "strategy_duplicate"


class UnknownStrategyError(RegistryError):
    reason = "strategy_unknown"


# --- persistence ---------------------------------------------------------


class PersistenceError(AlgoFrameworkError):
    reason = "persistence_failed"


class MigrationError(PersistenceError):
    """Schema migration could not be applied.

    ARCHITECTURE.md section 8 defect A4: 2.0.1 crashed mid-scan against a
    pre-existing DB because no migration runner existed.
    """

    reason = "migration_failed"


class AuditChainError(PersistenceError):
    """The audit hash chain does not verify. A row was altered or lost."""

    reason = "audit_chain_broken"


# --- clock ---------------------------------------------------------------


class ClockError(AlgoFrameworkError):
    reason = "clock_invalid"


class NaiveDatetimeError(ClockError):
    """A datetime arrived without a timezone.

    GUARDRAILS.md I2: a naive datetime.now() on a UTC host stamps a 10:15 IST
    scan as 04:45 and silently corrupts D7's noon switch, D8's ladder and 13:30
    override, D10 theta, context phases and the straddle/candle selector.
    """

    reason = "datetime_naive"
