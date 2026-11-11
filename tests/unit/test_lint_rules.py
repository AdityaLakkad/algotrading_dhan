"""The lint rules are Phase 0 acceptance criteria, so they are tested directly.

PLAN.md Phase 0:
  * "Lint provably fails a commit containing datetime.now() inside strategies/"
  * "Lint provably fails a commit containing `value or 0.0` on an Optional field"

"Provably" is the operative word. A lint rule nobody has watched fail is a rule
that might be matching nothing at all -- so each test writes a real offending
file into a temp tree and asserts the rule fires on it, and a matching clean
file and asserts it does not.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.lint import python_files, run


def _tree(tmp_path: Path, rel: str, source: str) -> Path:
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)
    return tmp_path


def _rules(tmp_path: Path) -> list[str]:
    return [v.rule for v in run(tmp_path)]


# --- I1: strategies are pure ---------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        "from datetime import datetime\ndef f():\n    return datetime.now()\n",
        "import random\ndef f():\n    return random.random()\n",
        "import httpx\ndef f():\n    return httpx.get('http://x')\n",
        "import os\ndef f():\n    return os.getenv('TOKEN')\n",
        "def f():\n    return open('/tmp/x').read()\n",
    ],
)
def test_impurity_in_strategies_is_caught(tmp_path: Path, source: str) -> None:
    root = _tree(tmp_path, "algoframework/strategies/demo/dimensions.py", source)
    assert "no-impurity-in-strategies" in _rules(root)


def test_pure_strategy_code_passes(tmp_path: Path) -> None:
    root = _tree(
        tmp_path,
        "algoframework/strategies/demo/dimensions.py",
        "def d1(iv_now: float, iv_base: float) -> int:\n"
        "    chg = (iv_now - iv_base) / iv_base * 100\n"
        "    if chg > 5.0:\n        return 5\n"
        "    return 4\n",
    )
    assert _rules(root) == []


def test_impurity_outside_strategies_is_not_flagged_by_that_rule(tmp_path: Path) -> None:
    """I1 is scoped to strategies/. The data layer is allowed to do I/O."""
    root = _tree(tmp_path, "algoframework/data/sources/dhan_rest.py", "import httpx\n")
    assert "no-impurity-in-strategies" not in _rules(root)


# --- I2: one clock, injected ---------------------------------------------


def test_naive_datetime_is_caught_anywhere(tmp_path: Path) -> None:
    root = _tree(
        tmp_path,
        "algoframework/runtime/session.py",
        "from datetime import datetime\ndef f():\n    return datetime.now()\n",
    )
    assert "no-naive-datetime" in _rules(root)


def test_clock_module_is_the_one_exemption(tmp_path: Path) -> None:
    root = _tree(
        tmp_path,
        "algoframework/core/clock.py",
        "from datetime import datetime\ndef now():\n    return datetime.now()\n",
    )
    assert "no-naive-datetime" not in _rules(root)


def test_aliased_datetime_import_does_not_evade_the_rule(tmp_path: Path) -> None:
    """A regex on 'datetime.now' misses this. The AST does not."""
    root = _tree(
        tmp_path,
        "algoframework/runtime/scheduler.py",
        "import datetime as dt\ndef f():\n    return dt.datetime.now()\n",
    )
    assert "no-naive-datetime" in _rules(root)


def test_datetime_now_in_a_string_is_not_a_violation(tmp_path: Path) -> None:
    """The rule must not fire on prose. A regex would."""
    root = _tree(
        tmp_path,
        "algoframework/runtime/session.py",
        'DOC = "never call datetime.now() here"\n# datetime.now() is banned\n',
    )
    assert _rules(root) == []


# --- I4: UNAVAILABLE is not 0.0 ------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        "def f(v: float | None) -> float:\n    return v or 0.0\n",
        "def f(v: float | None) -> float:\n    return v if v else 0\n",
        "def f(d: dict) -> float:\n    return d.get('oi', 0.0)\n",
    ],
)
def test_none_coercion_is_caught(tmp_path: Path, source: str) -> None:
    root = _tree(tmp_path, "algoframework/features/chain.py", source)
    assert "no-none-coercion" in _rules(root)


def test_guards_module_is_the_one_exemption(tmp_path: Path) -> None:
    """FINDINGS.md F-063: features/guards.py is the sole exemption."""
    root = _tree(
        tmp_path,
        "algoframework/features/guards.py",
        "def f(v: float | None) -> float:\n    return v or 0.0\n",
    )
    assert "no-none-coercion" not in _rules(root)


def test_explicit_named_guard_is_not_flagged(tmp_path: Path) -> None:
    """An explicit branch is what I4 asks for; it must not be punished."""
    root = _tree(
        tmp_path,
        "algoframework/features/chain.py",
        "def f(prev_close: float | None, ltp: float) -> float:\n"
        "    if prev_close is None or prev_close <= 0:\n"
        "        return 0.0\n"
        "    return (ltp - prev_close) / prev_close * 100\n",
    )
    assert _rules(root) == []


# --- section 2 rule 1: nothing armed -------------------------------------


def test_armed_config_is_caught(tmp_path: Path) -> None:
    root = _tree(tmp_path, "config/framework.yaml", "execution:\n  armed: true\n")
    assert "no-armed-config" in _rules(root)


def test_disarmed_config_passes(tmp_path: Path) -> None:
    root = _tree(tmp_path, "config/framework.yaml", "execution:\n  armed: false\n")
    assert _rules(root) == []


# --- the real tree --------------------------------------------------------


def test_the_committed_tree_is_clean(repo_root: Path) -> None:
    violations = run(repo_root)
    assert violations == [], "\n".join(v.render() for v in violations)


def test_only_tools_research_is_exempt(tmp_path: Path) -> None:
    """F-124: the offline research scripts are skipped by repo-relative prefix -- a folder that
    merely happens to be called "research" anywhere else is still linted."""
    for rel in (
        "tools/research/engine.py",
        "algoframework/research/x.py",
        "research/y.py",
        "tools/lint.py",
    ):
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("x = 1\n")
    got = {p.relative_to(tmp_path).as_posix() for p in python_files(tmp_path)}
    assert got == {"algoframework/research/x.py", "research/y.py", "tools/lint.py"}
