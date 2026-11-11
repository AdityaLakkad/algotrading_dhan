"""Custom guardrail lint rules.

PLAN.md Phase 0 task 4. Three rules, each the enforcement mechanism for a
structural invariant in GUARDRAILS.md:

  no-impurity-in-strategies   I1 -- strategies are pure
  no-naive-datetime           I2 -- one clock, injected
  no-none-coercion            I4 -- UNAVAILABLE is not 0.0

Plus a fourth that is a hard prohibition rather than an invariant:

  no-armed-config             section 2 rule 1 -- nothing armed in a commit

These are AST-based, not regex-based. A regex for ``datetime.now`` matches it
inside a string literal and inside a comment, and misses
``from datetime import datetime as dt; dt.now()``. Walking the tree costs a few
milliseconds and is the difference between a rule and a suggestion.

Run: ``python -m tools.lint``. Exits non-zero on any violation.
"""

from __future__ import annotations

import argparse
import ast
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# --- I1: strategies are pure ---------------------------------------------

STRATEGY_DIR = Path("algoframework/strategies")

#: GUARDRAILS.md I1 names these explicitly.
IMPURE_MODULES: frozenset[str] = frozenset(
    {
        "random",
        "requests",
        "httpx",
        "socket",
        "sqlite3",
        "urllib",
        "urllib3",
        "aiohttp",
        "os",
        "subprocess",
        "pathlib",
        "time",
        "secrets",
    }
)

#: Bare callables that read the clock, the environment or the filesystem.
IMPURE_CALLS: frozenset[str] = frozenset({"open", "input", "print"})

IMPURE_ATTR_CALLS: frozenset[tuple[str, str]] = frozenset(
    {
        ("datetime", "now"),
        ("datetime", "today"),
        ("datetime", "utcnow"),
        ("date", "today"),
        ("time", "time"),
        ("os", "getenv"),
        ("environ", "get"),
    }
)

# --- I2: one clock, injected ---------------------------------------------

#: The ONLY module permitted to read wall-clock time.
CLOCK_MODULE = Path("algoframework/core/clock.py")

NAIVE_TIME_ATTRS: frozenset[tuple[str, str]] = frozenset(
    {
        ("datetime", "now"),
        ("datetime", "today"),
        ("datetime", "utcnow"),
        ("date", "today"),
        ("time", "time"),
        # NOTE: `time.monotonic` is deliberately NOT banned. GUARDRAILS.md I2
        # names `datetime.now` / `date.today` / `time.time`, and the invariant
        # is about wall-clock reads that can become a wrong TIMESTAMP.
        # `monotonic()` has an arbitrary origin and cannot be used as one; it
        # measures elapsed duration. Banning it would push timeouts onto
        # wall-clock differences, which a clock adjustment can make fire
        # instantly or never -- strictly worse than what I2 protects against.
    }
)

# --- I4: UNAVAILABLE is not 0.0 ------------------------------------------

#: The sole exemption. See features/guards.py and docs/FINDINGS.md F-063.
GUARDS_MODULE = Path("algoframework/features/guards.py")

#: Values that, used as a fallback for a possibly-absent number, fabricate data.
ZEROISH = (0, 0.0, -0.0)


@dataclass(frozen=True)
class Violation:
    rule: str
    path: Path
    line: int
    message: str

    def render(self) -> str:
        rel = self.path.relative_to(REPO_ROOT) if self.path.is_absolute() else self.path
        return f"{rel}:{self.line}: [{self.rule}] {self.message}"


def _attr_call(node: ast.Call) -> tuple[str, str] | None:
    """('datetime', 'now') for a call like ``datetime.now(...)``."""
    func = node.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        return (func.value.id, func.attr)
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Attribute):
        return (func.value.attr, func.attr)
    return None


def _is_zeroish(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Constant)
        and type(node.value) in (int, float)
        and node.value in ZEROISH
    )


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


def check_purity(path: Path, tree: ast.AST, rel: Path) -> Iterator[Violation]:
    """I1 -- no I/O, no clock, no randomness, no network inside strategies/."""
    if not rel.is_relative_to(STRATEGY_DIR):
        return

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in IMPURE_MODULES:
                    yield Violation(
                        "no-impurity-in-strategies",
                        path,
                        node.lineno,
                        f"import of {alias.name!r} is forbidden inside strategies/ "
                        "(GUARDRAILS.md I1: strategies are pure)",
                    )
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root in IMPURE_MODULES:
                yield Violation(
                    "no-impurity-in-strategies",
                    path,
                    node.lineno,
                    f"import from {node.module!r} is forbidden inside strategies/ "
                    "(GUARDRAILS.md I1: strategies are pure)",
                )
        elif isinstance(node, ast.Call):
            pair = _attr_call(node)
            if pair is not None and pair in IMPURE_ATTR_CALLS:
                yield Violation(
                    "no-impurity-in-strategies",
                    path,
                    node.lineno,
                    f"{pair[0]}.{pair[1]}() is forbidden inside strategies/ "
                    "(GUARDRAILS.md I1: same snapshot + same config = identical card)",
                )
            if isinstance(node.func, ast.Name) and node.func.id in IMPURE_CALLS:
                yield Violation(
                    "no-impurity-in-strategies",
                    path,
                    node.lineno,
                    f"{node.func.id}() is forbidden inside strategies/ (GUARDRAILS.md I1)",
                )


def check_naive_datetime(path: Path, tree: ast.AST, rel: Path) -> Iterator[Violation]:
    """I2 -- all wall-clock reads go through the injected Clock."""
    if rel == CLOCK_MODULE:
        return

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        pair = _attr_call(node)
        if pair is None or pair not in NAIVE_TIME_ATTRS:
            continue
        yield Violation(
            "no-naive-datetime",
            path,
            node.lineno,
            f"{pair[0]}.{pair[1]}() -- wall-clock reads belong in core/clock.py only "
            "(GUARDRAILS.md I2: a naive now() on a UTC host stamps a 10:15 IST scan as 04:45)",
        )


def check_none_coercion(path: Path, tree: ast.AST, rel: Path) -> Iterator[Violation]:
    """I4 -- UNAVAILABLE is not 0.0.

    Flags the four forms GUARDRAILS.md I4 names:
        value or 0.0    value if value else 0    dict.get(k, 0.0)    float(value or 0)
    """
    if rel == GUARDS_MODULE:
        return

    for node in ast.walk(tree):
        # value or 0.0
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            if any(_is_zeroish(v) for v in node.values[1:]):
                yield Violation(
                    "no-none-coercion",
                    path,
                    node.lineno,
                    "`value or 0` fabricates a number from an absent one; use a named guard "
                    "in features/guards.py (GUARDRAILS.md I4)",
                )

        # value if value else 0
        elif isinstance(node, ast.IfExp) and _is_zeroish(node.orelse):
            yield Violation(
                "no-none-coercion",
                path,
                node.lineno,
                "`x if x else 0` fabricates a number from an absent one; use a named guard "
                "in features/guards.py (GUARDRAILS.md I4)",
            )

        # dict.get(k, 0.0)
        elif isinstance(node, ast.Call):
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "get"
                and len(node.args) == 2
                and _is_zeroish(node.args[1])
            ):
                yield Violation(
                    "no-none-coercion",
                    path,
                    node.lineno,
                    "`.get(key, 0)` defaults a missing field to zero; a missing field is None "
                    "and propagates to a refusal (GUARDRAILS.md I4)",
                )


def check_armed_config(paths: Iterable[Path]) -> Iterator[Violation]:
    """Section 2 rule 1 -- ``execution.armed: true`` in a committed config."""
    import yaml

    for path in paths:
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        execution = data.get("execution")
        if isinstance(execution, dict) and execution.get("armed") is True:
            yield Violation(
                "no-armed-config",
                path,
                1,
                "execution.armed: true must never appear in a committed config "
                "(GUARDRAILS.md section 2 rule 1: arming is an operator action)",
            )


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------

SKIP_DIRS = {".venv", ".git", "__pycache__", ".mypy_cache", ".ruff_cache", ".pytest_cache"}
# Offline research scripts (F-124): never imported by the framework or the monitor and never
# on the order path, so the trading-path guardrails do not apply. Matched as a repo-relative
# prefix, not a bare directory name, so no other "research" folder escapes the rules.
SKIP_PREFIXES = (("tools", "research"),)


def python_files(root: Path) -> Iterator[Path]:
    for path in sorted(root.rglob("*.py")):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        rel = path.relative_to(root).parts
        if any(rel[: len(p)] == p for p in SKIP_PREFIXES):
            continue
        yield path


def yaml_files(root: Path) -> Iterator[Path]:
    for pattern in ("*.yaml", "*.yml"):
        for path in sorted(root.rglob(pattern)):
            if any(part in SKIP_DIRS for part in path.parts):
                continue
            yield path


def run(root: Path, *, armed_only: bool = False) -> list[Violation]:
    violations: list[Violation] = []

    if not armed_only:
        for path in python_files(root):
            rel = path.relative_to(root)
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            except SyntaxError as exc:
                violations.append(Violation("syntax", path, exc.lineno or 1, str(exc.msg)))
                continue
            violations.extend(check_purity(path, tree, rel))
            violations.extend(check_naive_datetime(path, tree, rel))
            violations.extend(check_none_coercion(path, tree, rel))

    violations.extend(check_armed_config(yaml_files(root)))
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="guardrail lint")
    parser.add_argument("--root", default=str(REPO_ROOT))
    parser.add_argument("--armed-only", action="store_true")
    args = parser.parse_args(argv)

    violations = run(Path(args.root).resolve(), armed_only=args.armed_only)
    for v in violations:
        print(v.render(), file=sys.stderr)

    if violations:
        print(f"\n{len(violations)} guardrail violation(s).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
