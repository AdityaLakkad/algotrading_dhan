"""GUARDRAILS.md section 2 rule 8 -- no secrets in logs."""

from __future__ import annotations

import io
import json
import logging

import pytest

from algoframework.observability.logging import REDACTED, configure, get_logger

FAKE_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMTA5MzQ1NDc5In0.s3cr3tsignatureXYZ"
FAKE_TOKEN = "abcdef0123456789abcdef0123456789abcdef0123456789"


def _emit(**kw: object) -> dict[str, object]:
    buf = io.StringIO()
    configure(level=logging.INFO, stream=buf)
    get_logger("t").info("event", **kw)
    parsed: dict[str, object] = json.loads(buf.getvalue().strip().splitlines()[-1])
    return parsed


def test_secret_named_keys_are_redacted() -> None:
    """PLAN.md Phase 0 acceptance: secrets redacted, tested with a fake token."""
    out = _emit(dhan_access_token=FAKE_JWT, client_id="1109345479", password="hunter2")
    assert out["dhan_access_token"] == REDACTED
    assert out["client_id"] == REDACTED
    assert out["password"] == REDACTED
    assert FAKE_JWT not in json.dumps(out)


def test_tokens_under_innocent_key_names_are_still_redacted() -> None:
    """The dangerous case is the one nobody labelled."""
    out = _emit(note=f"authorization header was {FAKE_JWT}")
    assert out["note"] == REDACTED

    out = _emit(detail=FAKE_TOKEN)
    assert out["detail"] == REDACTED


def test_nested_structures_are_redacted() -> None:
    out = _emit(request={"headers": {"access_token": FAKE_JWT}, "url": "/orders"})
    assert json.dumps(out).count(FAKE_JWT) == 0
    assert out["request"]["headers"]["access_token"] == REDACTED  # type: ignore[index]


def test_ordinary_market_values_survive() -> None:
    """Redaction must not eat the data the operator actually needs at 09:20."""
    out = _emit(spot=24330.0, verdict="skip", d1=5, security_id="47005")
    assert out["spot"] == 24330.0
    assert out["verdict"] == "skip"
    assert out["d1"] == 5
    assert out["security_id"] == "47005"


def test_warnings_always_carry_a_reason_code() -> None:
    """WORKFLOW.md section 7: log every refusal with a reason code."""
    buf = io.StringIO()
    configure(level=logging.INFO, stream=buf)
    get_logger("t").warning("refused")
    out = json.loads(buf.getvalue().strip().splitlines()[-1])
    assert out["reason"] == "unspecified"

    buf2 = io.StringIO()
    configure(level=logging.INFO, stream=buf2)
    get_logger("t").warning("refused", reason="snapshot_stale")
    assert json.loads(buf2.getvalue().strip().splitlines()[-1])["reason"] == "snapshot_stale"


def test_output_is_json_lines() -> None:
    buf = io.StringIO()
    configure(level=logging.INFO, stream=buf)
    log = get_logger("t")
    log.info("one", a=1)
    log.info("two", b=2)
    lines = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
    assert len(lines) == 2
    for line in lines:
        json.loads(line)  # each line parses independently


@pytest.mark.parametrize(
    "key", ["api_key", "apiKey", "AUTHORIZATION", "session_token", "accountId"]
)
def test_secret_key_matching_is_case_insensitive_and_broad(key: str) -> None:
    out = _emit(**{key: "value-that-should-not-appear"})
    assert out[key] == REDACTED
