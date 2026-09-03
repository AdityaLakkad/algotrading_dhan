from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture(scope="session")
def scripmaster_fixture(repo_root: Path) -> Path:
    """A REAL Dhan payload, row-filtered. See the fixture's PROVENANCE.md."""
    return repo_root / "tests/fixtures/scripmaster/dhan_scrip_master_nifty_20260826.csv"
