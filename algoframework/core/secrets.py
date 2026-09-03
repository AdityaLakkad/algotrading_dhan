"""Secret loading and a type that refuses to leak.

GUARDRAILS.md section 2 rule 8: no secrets, tokens or account IDs in code, config,
logs or commit messages. `observability/logging.py` redacts at the logging
boundary; this module attacks the same problem one layer earlier, by making a
secret hard to print in the first place.

``Secret`` wraps a string and returns ``<redacted>`` from ``__repr__`` and
``__str__``. That covers f-strings, ``print()``, ``%``-formatting, exception
messages and tracebacks -- the paths that actually leak credentials in practice.
Getting the real value requires calling ``.reveal()``, which is greppable, so
"where does this token escape to" is a search rather than an audit.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from algoframework.core.errors import ConfigError, MissingConfigKeyError

#: KEY=VALUE, tolerating `export ` and surrounding quotes.
_LINE_RE = re.compile(
    r"""^\s*(?:export\s+)?(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?P<value>.*?)\s*$"""
)


@dataclass(frozen=True, slots=True)
class Secret:
    """A string that does not print itself.

    Deliberately not a ``str`` subclass: inheriting from ``str`` would make it
    silently interpolate into f-strings and log lines, which is the exact
    failure this exists to prevent.
    """

    _value: str

    def reveal(self) -> str:
        """Return the real value. Grep for ``.reveal()`` to audit every use."""
        return self._value

    def __repr__(self) -> str:
        return "<redacted>"

    def __str__(self) -> str:
        return "<redacted>"

    def __bool__(self) -> bool:
        return bool(self._value)

    def __len__(self) -> int:
        return len(self._value)

    def fingerprint(self) -> str:
        """A short, non-reversible identifier for logs.

        Enough to answer "is this the same token as yesterday" without
        revealing anything. Never the value, never a prefix of it.
        """
        import hashlib

        return hashlib.sha256(self._value.encode()).hexdigest()[:8]


def parse_env_text(text: str) -> dict[str, str]:
    """Parse dotenv-style text. Comments and blank lines ignored."""
    out: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _LINE_RE.match(line)
        if match is None:
            continue
        value = match.group("value")
        # Strip one layer of matching quotes.
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        out[match.group("key")] = value
    return out


def load_env_file(path: Path | str, *, required: bool = True) -> dict[str, str]:
    """Read a ``.dhan_env``-style file.

    Warns (by raising) if the file is world- or group-readable. the strategy spec
    section 30.1: ``chmod 600 .dhan_env`` -- "never in a backup, a log, or chat".
    """
    path = Path(path)
    if not path.exists():
        if required:
            raise MissingConfigKeyError(f"secrets file not found: {path}")
        return {}

    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        raise ConfigError(
            f"{path} is mode {mode:03o}; it must not be readable by group or other. "
            f"Run: chmod 600 {path}",
            reason="secrets_file_permissions",
        )

    return parse_env_text(path.read_text(encoding="utf-8"))


def resolve_secret(
    key: str,
    *,
    env_file: dict[str, str] | None = None,
    environ: dict[str, str] | None = None,
    required: bool = True,
) -> Secret | None:
    """Look a secret up in the process environment, then the env file.

    The process environment wins, so an operator can override for one run
    without editing a file they might forget to change back.
    """
    if environ is None:
        environ = dict(os.environ)

    value = environ.get(key) or (env_file or {}).get(key)
    if not value:
        if required:
            raise MissingConfigKeyError(
                f"{key} is not set. Put it in .dhan_env or export it.",
            )
        return None
    return Secret(value)
