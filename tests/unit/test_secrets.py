"""GUARDRAILS.md section 2 rule 8 -- a secret that will not print itself."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from algoframework.core.errors import ConfigError, MissingConfigKeyError
from algoframework.core.secrets import Secret, load_env_file, parse_env_text, resolve_secret

FAKE = "eyJhbGciOiJIUzI1NiJ9.PAYLOAD.s1gn4tur3"


@pytest.mark.parametrize(
    "render",
    [repr, str, lambda s: f"{s}", lambda s: "%s" % s, lambda s: f"{s}"],  # noqa: UP031
)
def test_secret_never_renders_its_value(render) -> None:  # type: ignore[no-untyped-def]
    """Every string path that leaks a credential in practice."""
    assert FAKE not in render(Secret(FAKE))


def test_secret_survives_an_exception_message() -> None:
    """Tracebacks are the most common accidental exfiltration route."""
    s = Secret(FAKE)
    try:
        raise ValueError(f"failed with {s}")
    except ValueError as exc:
        assert FAKE not in str(exc)


def test_secret_is_not_a_str_subclass() -> None:
    """A str subclass would interpolate silently and defeat the whole point."""
    assert not isinstance(Secret(FAKE), str)


def test_reveal_returns_the_value() -> None:
    assert Secret(FAKE).reveal() == FAKE


def test_fingerprint_identifies_without_revealing() -> None:
    a, b = Secret(FAKE), Secret(FAKE)
    assert a.fingerprint() == b.fingerprint()
    assert a.fingerprint() != Secret(FAKE + "x").fingerprint()
    assert FAKE[:8] not in a.fingerprint()


def test_secret_is_falsey_when_empty() -> None:
    assert not Secret("")
    assert Secret("x")


def test_logging_a_secret_does_not_leak(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO):
        logging.getLogger("t").info("token=%s", Secret(FAKE))
    assert FAKE not in caplog.text


# --- env file parsing ----------------------------------------------------


def test_parses_export_quotes_and_comments() -> None:
    parsed = parse_env_text(
        '# a comment\nexport DHAN_CLIENT_ID=1109345479\nDHAN_ACCESS_TOKEN="abc.def.ghi"\n\nEMPTY=\n'
    )
    assert parsed["DHAN_CLIENT_ID"] == "1109345479"
    assert parsed["DHAN_ACCESS_TOKEN"] == "abc.def.ghi"
    assert parsed["EMPTY"] == ""


def test_world_readable_secrets_file_is_refused(tmp_path: Path) -> None:
    """the strategy spec: chmod 600. Enforced, not suggested."""
    p = tmp_path / ".dhan_env"
    p.write_text("DHAN_ACCESS_TOKEN=x\n")
    p.chmod(0o644)
    with pytest.raises(ConfigError, match="chmod 600"):
        load_env_file(p)
    p.chmod(0o600)
    assert load_env_file(p)["DHAN_ACCESS_TOKEN"] == "x"


def test_missing_file_raises_when_required(tmp_path: Path) -> None:
    with pytest.raises(MissingConfigKeyError):
        load_env_file(tmp_path / "nope", required=True)
    assert load_env_file(tmp_path / "nope", required=False) == {}


def test_process_env_overrides_the_file() -> None:
    """An operator must be able to override for one run without editing a file."""
    got = resolve_secret("K", env_file={"K": "from-file"}, environ={"K": "from-env"})
    assert got is not None and got.reveal() == "from-env"


def test_missing_required_secret_raises() -> None:
    with pytest.raises(MissingConfigKeyError, match="K"):
        resolve_secret("K", env_file={}, environ={})
    assert resolve_secret("K", env_file={}, environ={}, required=False) is None
