"""Atomic persistence of a rotated token.

RenewToken expires the current token the moment it succeeds, so the write that
follows is the single point at which this system can lock itself out. These
tests attack that write.
"""

from __future__ import annotations

import importlib.util
import stat
import sys
from pathlib import Path

import pytest

from algoframework.core.secrets import Secret

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def autologin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    """Load autologin.py with ENV_PATH redirected into a temp dir."""
    spec = importlib.util.spec_from_file_location("autologin_under_test", ROOT / "autologin.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["autologin_under_test"] = module
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "ENV_PATH", tmp_path / ".dhan_env")
    return module


def test_replaces_the_token_and_preserves_everything_else(autologin) -> None:  # type: ignore[no-untyped-def]
    """Comments, other keys and their order must survive a rotation."""
    autologin.ENV_PATH.write_text(
        "# Dhan credentials\n"
        "DHAN_CLIENT_ID=1109345479\n"
        "DHAN_ACCESS_TOKEN=old.token.here\n"
        "DHAN_PIN=1234\n"
    )
    autologin.ENV_PATH.chmod(0o600)

    autologin.write_token(Secret("new.token.value"))

    text = autologin.ENV_PATH.read_text()
    assert "DHAN_ACCESS_TOKEN=new.token.value" in text
    assert "old.token.here" not in text
    assert "# Dhan credentials" in text
    assert "DHAN_CLIENT_ID=1109345479" in text
    assert "DHAN_PIN=1234" in text
    # order preserved
    assert text.index("DHAN_CLIENT_ID") < text.index("DHAN_ACCESS_TOKEN") < text.index("DHAN_PIN")


def test_preserves_the_export_prefix(autologin) -> None:  # type: ignore[no-untyped-def]
    """the strategy spec sources this file with `set -a; . ./.dhan_env`."""
    autologin.ENV_PATH.write_text("export DHAN_ACCESS_TOKEN=old\n")
    autologin.ENV_PATH.chmod(0o600)
    autologin.write_token(Secret("new"))
    assert autologin.ENV_PATH.read_text().strip() == "export DHAN_ACCESS_TOKEN=new"


def test_appends_when_the_key_is_absent(autologin) -> None:  # type: ignore[no-untyped-def]
    autologin.ENV_PATH.write_text("DHAN_CLIENT_ID=1109345479\n")
    autologin.ENV_PATH.chmod(0o600)
    autologin.write_token(Secret("fresh"))
    assert "DHAN_ACCESS_TOKEN=fresh" in autologin.ENV_PATH.read_text()


def test_creates_the_file_when_missing(autologin) -> None:  # type: ignore[no-untyped-def]
    assert not autologin.ENV_PATH.exists()
    autologin.write_token(Secret("fresh"))
    assert "DHAN_ACCESS_TOKEN=fresh" in autologin.ENV_PATH.read_text()


def test_result_is_mode_600(autologin) -> None:  # type: ignore[no-untyped-def]
    """A rotation must never widen the permissions of a credentials file."""
    autologin.write_token(Secret("fresh"))
    mode = autologin.ENV_PATH.stat().st_mode & 0o777
    assert mode == stat.S_IRUSR | stat.S_IWUSR, f"got {mode:03o}"


def test_a_commented_out_token_line_is_not_treated_as_the_key(autologin) -> None:  # type: ignore[no-untyped-def]
    autologin.ENV_PATH.write_text(
        "# DHAN_ACCESS_TOKEN=disabled.old.value\nDHAN_ACCESS_TOKEN=live\n"
    )
    autologin.ENV_PATH.chmod(0o600)
    autologin.write_token(Secret("new"))
    text = autologin.ENV_PATH.read_text()
    assert "# DHAN_ACCESS_TOKEN=disabled.old.value" in text
    assert "DHAN_ACCESS_TOKEN=new" in text


def test_failed_write_leaves_the_original_intact(  # type: ignore[no-untyped-def]
    autologin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash mid-rotation must not truncate the credentials file.

    This is the lock-yourself-out scenario: the old token is already dead, and
    a half-written file means the new one is unrecoverable too.
    """
    autologin.ENV_PATH.write_text("DHAN_ACCESS_TOKEN=original\n")
    autologin.ENV_PATH.chmod(0o600)

    def boom(*args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(autologin.os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        autologin.write_token(Secret("new"))

    assert autologin.ENV_PATH.read_text() == "DHAN_ACCESS_TOKEN=original\n"


def test_failed_write_leaves_no_temp_file_behind(  # type: ignore[no-untyped-def]
    autologin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stray .tmp is a world-readable copy of a live credential."""
    autologin.ENV_PATH.write_text("DHAN_ACCESS_TOKEN=original\n")
    autologin.ENV_PATH.chmod(0o600)
    monkeypatch.setattr(
        autologin.os, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError("x"))
    )
    with pytest.raises(OSError):
        autologin.write_token(Secret("new"))
    leftovers = list(autologin.ENV_PATH.parent.glob(".dhan_env.*"))
    assert leftovers == [], f"temp files left behind: {leftovers}"


def test_temp_file_is_written_in_the_same_directory(autologin) -> None:  # type: ignore[no-untyped-def]
    """os.replace is only atomic within one filesystem."""
    seen: list[str] = []
    real = autologin.tempfile.mkstemp

    def spy(*args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        seen.append(str(kwargs.get("dir")))
        return real(*args, **kwargs)

    autologin.tempfile.mkstemp = spy
    try:
        autologin.write_token(Secret("fresh"))
    finally:
        autologin.tempfile.mkstemp = real
    assert seen == [str(autologin.ENV_PATH.parent)]


def test_the_written_token_round_trips_through_the_loader(autologin) -> None:  # type: ignore[no-untyped-def]
    """The whole point: what we write must be what we read back."""
    from algoframework.core.secrets import load_env_file

    token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abcDEF-_123"
    autologin.write_token(Secret(token))
    assert load_env_file(autologin.ENV_PATH)["DHAN_ACCESS_TOKEN"] == token
