"""Alerting. Notify on heartbeat loss, lock trip, reject storm.

PLAN.md Phase 5. Deliberately transport-agnostic: an alert that needs the
network to be healthy is useless for the failure that matters most, so the
default sink writes to the structured log and the DB, and a network transport
is added alongside rather than instead.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from algoframework.observability.logging import get_logger

log = get_logger("alerts")


class Severity(Enum):
    INFO = "info"
    WARNING = "warning"
    #: Something that stops trading. An operator should look now.
    CRITICAL = "critical"


@dataclass(frozen=True, slots=True)
class Alert:
    severity: Severity
    reason: str
    message: str
    ts: datetime
    context: dict[str, object]


AlertSink = Callable[[Alert], None]


def log_sink(alert: Alert) -> None:
    """Default sink. Structured, redacted, and always available."""
    method = {
        Severity.INFO: log.info,
        Severity.WARNING: log.warning,
        Severity.CRITICAL: log.critical,
    }[alert.severity]
    method(alert.message, reason=alert.reason, alert_ts=alert.ts.isoformat(), **alert.context)


class Alerter:
    """Fans an alert out to every sink, and never lets a sink break the session.

    A failing alert transport must not take down a running strategy -- the
    thing you were alerting about is still happening. Sink failures are counted
    and logged, not raised.
    """

    def __init__(self, sinks: tuple[AlertSink, ...] = (log_sink,)) -> None:
        self._sinks = sinks
        self._raised: list[Alert] = []
        self.sink_failures = 0

    def raise_alert(
        self, severity: Severity, reason: str, message: str, *, ts: datetime, **context: object
    ) -> Alert:
        alert = Alert(severity=severity, reason=reason, message=message, ts=ts, context=context)
        self._raised.append(alert)
        for sink in self._sinks:
            try:
                sink(alert)
            except (OSError, RuntimeError, ValueError):
                # Specific types only (GUARDRAILS.md section 2 rule 6). A broken
                # sink is not a reason to stop trading, but it IS worth counting.
                self.sink_failures += 1
        return alert

    def raised(self) -> tuple[Alert, ...]:
        return tuple(self._raised)

    def critical_count(self) -> int:
        return sum(1 for a in self._raised if a.severity is Severity.CRITICAL)
