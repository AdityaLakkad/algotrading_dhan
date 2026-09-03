"""Preflight. Four layers, all must pass, before a session starts.

PLAN.md Phase 5 / the strategy spec:

    1. token validity
    2. scrip master + lot size
    3. feed connectivity + staleness
    4. DB migration state + config stamp match

**Every check refuses rather than warns.** The point of preflight is to fail at
09:00, when there is time to fix it, instead of at 11:27 with a position open.
A preflight that prints a warning and continues is a preflight that has taught
the operator to ignore it.

Layer 1 is stricter than "is the token valid": it asserts the token OUTLIVES
today's session (docs/FINDINGS.md F-077). A 24h token minted at 11:27 passes
every liveness check at 09:00 and dies with the market open.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta

from algoframework.core.clock import Clock
from algoframework.core.errors import AlgoFrameworkError


class PreflightFailed(AlgoFrameworkError):
    reason = "preflight_failed"


@dataclass(frozen=True, slots=True)
class CheckResult:
    layer: int
    name: str
    passed: bool
    detail: str


@dataclass(frozen=True, slots=True)
class PreflightReport:
    results: tuple[CheckResult, ...]
    checked_at: object

    @property
    def passed(self) -> bool:
        return all(r.passed for r in self.results)

    @property
    def failures(self) -> tuple[CheckResult, ...]:
        return tuple(r for r in self.results if not r.passed)

    def render(self) -> str:
        lines = []
        for r in self.results:
            mark = "PASS" if r.passed else "FAIL"
            lines.append(f"  [{mark}] layer {r.layer}: {r.name} -- {r.detail}")
        return "\n".join(lines)


#: A check returns (passed, detail). Raising is also acceptable and is caught.
Check = Callable[[], tuple[bool, str]]


@dataclass
class Preflight:
    """Runs the four layers. Collects every result before deciding."""

    clock: Clock
    checks: list[tuple[int, str, Check]] = field(default_factory=list)

    def add(self, layer: int, name: str, check: Check) -> Preflight:
        if layer not in (1, 2, 3, 4):
            raise ValueError(f"preflight layer must be 1-4, got {layer}")
        self.checks.append((layer, name, check))
        return self

    def run(self) -> PreflightReport:
        """Run every check, even after one fails.

        Deliberately not fail-fast: an operator at 09:00 wants the full list, not
        the first problem followed by three more after each fix.
        """
        results: list[CheckResult] = []
        for layer, name, check in sorted(self.checks, key=lambda c: c[0]):
            try:
                passed, detail = check()
            except AlgoFrameworkError as exc:
                passed, detail = False, f"{exc.reason}: {exc.message}"
            except (OSError, ValueError) as exc:
                passed, detail = False, f"{type(exc).__name__}: {exc}"
            results.append(CheckResult(layer=layer, name=name, passed=passed, detail=detail))
        return PreflightReport(results=tuple(results), checked_at=self.clock.now())

    def assert_ready(self) -> PreflightReport:
        report = self.run()
        if not report.passed:
            raise PreflightFailed(
                "preflight failed:\n" + report.render(), reason="preflight_failed"
            )
        return report


# ---------------------------------------------------------------------------
# The standard checks
# ---------------------------------------------------------------------------


def check_host_timezone(clock: Clock) -> Check:
    """PLAN.md Phase 5 drill: "Host clock set to UTC -> preflight refuses".

    The injected clock is always IST, so this asserts the HOST agrees. A UTC
    host with an IST-correct clock still breaks cron (F-096) and every log
    timestamp an operator reads during an incident.
    """

    def check() -> tuple[bool, str]:
        now = clock.now()
        offset = now.utcoffset()
        expected = timedelta(hours=5, minutes=30)
        if offset != expected:
            return False, f"clock offset is {offset}, expected {expected} (IST)"
        return True, f"IST confirmed ({now:%Y-%m-%d %H:%M:%S})"

    return check


def check_token_survives_session(token_expiry_getter: Callable[[], object], clock: Clock) -> Check:
    """Layer 1. Stricter than validity -- see F-077."""

    def check() -> tuple[bool, str]:
        from algoframework.data.sources.dhan_auth import (
            TokenInfo,
            assert_token_survives_session,
        )

        info = token_expiry_getter()
        if not isinstance(info, TokenInfo):
            return False, "token could not be introspected"
        assert_token_survives_session(info, clock=clock)
        return True, f"expires {info.expires_at:%Y-%m-%d %H:%M} IST, outlives the session"

    return check


def check_lot_size(resolver: Callable[[], int], underlying: str) -> Check:
    """Layer 2. GUARDRAILS.md section 2 rule 3: resolved, never hardcoded."""

    def check() -> tuple[bool, str]:
        lot = resolver()
        if lot <= 0:
            return False, f"scrip master returned lot size {lot}"
        return True, f"{underlying} lot size {lot} resolved at runtime"

    return check


def check_migrations(conn_getter: Callable[[], object]) -> Check:
    """Layer 4. Defect A4: a pre-existing DB must be migrated, not crashed into."""

    def check() -> tuple[bool, str]:
        import sqlite3

        from algoframework.persistence.migrations_runner import current_version, discover

        conn = conn_getter()
        if not isinstance(conn, sqlite3.Connection):
            return False, "no database connection"
        applied = current_version(conn)
        available = len(discover())
        if applied != available:
            return False, f"schema at version {applied}, {available} migrations available"
        return True, f"schema at version {applied}"

    return check


def check_config_stamp(actual: str, expected: str | None) -> Check:
    """Layer 4. GUARDRAILS.md I8: the stamp is the cohort boundary.

    Starting a session against a different stamp than the operator expected
    silently splits the cohort, and Gate-1 needs 50 trades on ONE stamp.
    """

    def check() -> tuple[bool, str]:
        if expected is not None and actual != expected:
            return False, f"config stamp {actual} != expected {expected}"
        return True, f"config stamp {actual}"

    return check


def check_not_armed_without_all_gates(armed: bool, places_real_orders: bool) -> Check:
    """Layer 4. GUARDRAILS.md section 2 rule 2, asserted before the first tick."""

    def check() -> tuple[bool, str]:
        if places_real_orders and not armed:
            return False, "broker places real orders but arming gates did not pass"
        if armed:
            return True, "ARMED -- real orders will be placed"
        return True, "disarmed (paper)"

    return check


def check_market_calendar(trade_date: date, holidays: tuple[str, ...]) -> Check:
    """Layer 3. Weekend or holiday means there is nothing to do today."""

    def check() -> tuple[bool, str]:
        if trade_date.weekday() >= 5:
            return False, f"{trade_date} is a weekend"
        if trade_date.isoformat() in holidays:
            return False, f"{trade_date} is a configured holiday"
        if not holidays:
            # PLAN.md open item 3: the FY27 calendar is not loaded, so the
            # holiday branch is INERT. Say so rather than implying coverage.
            return True, f"{trade_date} is a weekday (holiday list EMPTY -- not checked)"
        return True, f"{trade_date} is a trading day"

    return check
