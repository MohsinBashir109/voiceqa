"""Regression tests: the project's test conventions, and proof a new test fails then passes."""

import os
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from voiceqa.e2e.results import E2EError, E2EResult, cap, scrub
from voiceqa.e2e.runner import PRESETS, TIMEOUT, detect_runner, run, with_test
from voiceqa.profile import E2E

EXAMPLE_CAP = 8000
_LISTED = 30
_SKIP_DIRS = {"node_modules", "venv", "dist", "build", "__pycache__", "site-packages", "target"}
_CODE = {".py", ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".jsx", ".tsx"}
_TEST_FOLDERS = {"tests", "specs", "cases", "scenarios"}
_JS_TEST = re.compile(r"\.(spec|test|cy)(\.[cm]?[jt]sx?)$")

Observed = Literal["failed", "passed", "not run"]


@dataclass(frozen=True)
class Conventions:
    runner: str
    tests_dir: str | None
    example_test: str | None
    example_content: str
    naming: str | None
    existing_tests: list[str]
    run_one: str | None
    select: str


@dataclass(frozen=True)
class Proof:
    test: str
    expected: Literal["fail", "pass"]
    observed: Observed
    proven: bool
    result: E2EResult


def conventions(project_dir: Path, e2e: E2E, *, content_cap: int = EXAMPLE_CAP) -> Conventions:
    """What a new test needs to look like the project's own, and how to run it alone."""
    root = project_dir.resolve()
    runner = detect_runner(e2e.command)
    tests_dir = _inside(root, e2e.tests_dir)
    example = _inside(root, e2e.example_test)
    if tests_dir is None and example is not None:
        tests_dir = example.parent
    found = _test_files(tests_dir, e2e.command) if tests_dir and tests_dir.is_dir() else []
    if example is None and found:
        example = found[0]
    content, run_one = "", None
    if example is not None and example.is_file():
        content = cap(scrub(example.read_text("utf-8", errors="replace")), content_cap)
        rel = _rel(root, example)
        # A custom runner is handed a test's name, which is its file name without the suffix.
        run_one = scrub(with_test(e2e.command, Path(rel).stem if runner == "custom" else rel))
    counts = Counter(_pattern(p.name) for p in found)
    return Conventions(
        runner=runner,
        tests_dir=_rel(root, tests_dir) if tests_dir else None,
        example_test=_rel(root, example) if example else None,
        example_content=content,
        naming=counts.most_common(1)[0][0] if counts else None,
        existing_tests=[_rel(root, p) for p in found[:_LISTED]],
        run_one=run_one,
        select=PRESETS[runner].select,
    )


def prove_fails_then_passes(
    project_dir: Path,
    e2e: E2E,
    test: str,
    expect: Literal["fail", "pass"],
    *,
    timeout: float = TIMEOUT,
) -> Proof:
    """Run one test; call it with expect="fail" before the fix and expect="pass" after it."""
    result = run(project_dir, e2e, test=test, timeout=timeout)
    observed = _observed(result)
    wanted = "failed" if expect == "fail" else "passed"
    return Proof(test, expect, observed, observed == wanted, result)


def _observed(result: E2EResult) -> Observed:
    if result.error:
        return "not run"
    if result.failures:
        return "failed"
    if result.totals.passed:
        return "passed"
    if result.adapter == "exit code":
        return "passed" if result.exit_code == 0 else "failed"
    return "not run"


def _inside(root: Path, rel: str | None) -> Path | None:
    if not rel:
        return None
    path = (root / rel).resolve()
    if not path.is_relative_to(root):
        raise E2EError(f"{rel} is outside the project")
    return path if path.exists() else None


def _test_files(tests_dir: Path, command: str) -> list[Path]:
    runner_files = {Path(token).name for token in command.split()}
    code: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(tests_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS and not d.startswith("."))
        code += [
            Path(dirpath, name)
            for name in sorted(filenames)
            if Path(name).suffix in _CODE
            and not name.startswith(("_", "."))
            and name not in runner_files
        ]
    named = [
        p for p in code if _pattern(p.name) in ("test_*.py", "*_test.py") or _JS_TEST.search(p.name)
    ]
    if named:
        return named
    # A custom runner's tests have no test suffix: take the folder holding most code files.
    folders = Counter(p.parent for p in code)
    if not folders:
        return []
    folder = max(folders, key=lambda f: (f.name in _TEST_FOLDERS, folders[f]))
    return [p for p in code if p.parent == folder]


def _pattern(name: str) -> str:
    if match := _JS_TEST.search(name):
        return f"*.{match[1]}{match[2]}"
    if name.startswith("test_") and name.endswith(".py"):
        return "test_*.py"
    if name.endswith("_test.py"):
        return "*_test.py"
    return f"*{Path(name).suffix}"


def _rel(root: Path, path: Path) -> str:
    return Path(os.path.relpath(path, root)).as_posix()
