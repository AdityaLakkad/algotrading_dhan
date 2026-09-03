"""structlog -> JSON lines, with secret redaction.

PLAN.md Phase 0 task 9. GUARDRAILS.md section 2 rule 7 bans ``print()`` in
library code; rule 8 bans secrets, tokens and account IDs in code, config,
**logs** or commit messages.

Redaction is a processor in the structlog pipeline rather than a discipline at
call sites, because a discipline fails exactly once and the failure is
permanent -- a token in a log line is a token on disk, in a backup, and in
whatever you pasted the log into.

Two layers:
  * key-based -- any key whose name looks secret is replaced wholesale;
  * value-based -- anything shaped like a JWT or a long opaque token is
    replaced even under an innocent key name, because the dangerous case is
    the one nobody labelled.
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import MutableMapping
from typing import Any

import structlog

REDACTED = "<redacted>"

#: Key substrings that mark a value as secret. Matched case-insensitively on
#: the whole key, so "dhan_access_token" and "clientId" both hit.
SECRET_KEY_PARTS: tuple[str, ...] = (
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "access_key",
    "authorization",
    "auth",
    "client_id",
    "clientid",
    "account_id",
    "accountid",
    "session_token",
    "cookie",
)

#: Value shapes that are secret regardless of key name.
SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    # JWT: three base64url segments separated by dots.
    re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\b"),
    # Long opaque hex/base64-ish blobs -- access tokens, API keys.
    re.compile(r"\b[A-Za-z0-9_\-]{40,}\b"),
)


def _is_secret_key(key: str) -> bool:
    lowered = key.lower()
    return any(part in lowered for part in SECRET_KEY_PARTS)


def _redact_value(value: Any) -> Any:
    """Redact a single value, recursing into containers."""
    if isinstance(value, str):
        for pattern in SECRET_VALUE_PATTERNS:
            if pattern.search(value):
                return REDACTED
        return value
    if isinstance(value, MutableMapping):
        return {
            k: (REDACTED if _is_secret_key(str(k)) else _redact_value(v)) for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        rebuilt = [_redact_value(v) for v in value]
        return type(value)(rebuilt) if isinstance(value, tuple) else rebuilt
    return value


def redact_secrets(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """structlog processor: strip anything that looks like a credential.

    Applied to every event, including exception text -- a traceback that echoes
    a request header is the most common way a token reaches disk.
    """
    for key in list(event_dict):
        if _is_secret_key(str(key)):
            event_dict[key] = REDACTED
        else:
            event_dict[key] = _redact_value(event_dict[key])
    return event_dict


def add_reason_code(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """Ensure every WARNING-or-worse event carries a reason code.

    WORKFLOW.md section 7: "Log every refusal with a reason code, not a generic
    message." Rather than trusting call sites, anything at warning or above
    without one is tagged ``unspecified`` -- which is greppable, and therefore
    findable and fixable.
    """
    level = event_dict.get("level")
    if level in ("warning", "error", "critical") and "reason" not in event_dict:
        event_dict["reason"] = "unspecified"
    return event_dict


def configure(*, level: int = logging.INFO, stream: Any = None, json_output: bool = True) -> None:
    """Configure structlog for the process. Idempotent."""
    logging.basicConfig(
        format="%(message)s",
        stream=stream if stream is not None else sys.stdout,
        level=level,
        force=True,
    )

    renderer: Any = (
        structlog.processors.JSONRenderer(sort_keys=True)
        if json_output
        else structlog.dev.ConsoleRenderer(colors=False)
    )

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            add_reason_code,
            structlog.processors.TimeStamper(fmt="iso", utc=False),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            # Redaction runs LAST before rendering, so it also sees keys added
            # by every processor above it, including formatted exception text.
            redact_secrets,
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str) -> Any:
    """A bound logger. Use this, never ``print()``."""
    return structlog.get_logger(name)
