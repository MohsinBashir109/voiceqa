import shlex
import sys
from pathlib import Path

import pytest

from voiceqa.e2e import E2EError, check_e2e, conventions, missing_program, prove_fails_then_passes
from voiceqa.profile import E2E
from voiceqa.redact import REDACTED

PYTHON = shlex.quote(sys.executable)


def _make(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def _snapshot(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


PLAYWRIGHT = {
    "playwright.config.ts": "export default { testDir: 'e2e' }\n",
    "e2e/cart.spec.ts": "test('adds an item', async ({ page }) => {\n  await page.goto('/')\n})\n",
    "e2e/login.spec.ts": "test('signs in', async () => {})\n",
    "e2e/helpers/session.ts": "export const user = 'ann'\n",
    "node_modules/pkg/x.spec.ts": "ignored\n",
}

PYTEST = {
    "tests/e2e/conftest.py": "import pytest\n",
    "tests/e2e/test_login.py": "def test_signs_in(page):\n    pass\n",
    "tests/e2e/test_cart.py": "def test_total(page):\n    pass\n",
}

# A custom runner whose tests carry no test suffix; helpers sit beside the runner.
CUSTOM = {
    "e2e/run.py": "import sys\n",
    "e2e/config.py": "BASE = 'http://localhost:5173'\n",
    "e2e/helpers.py": "def login(page): ...\n",
    "e2e/tests/cart_total.py": "LABEL = 'Cart totals add up'\n\ndef run(page): ...\n",
    "e2e/tests/coupon_apply.py": "def run(page): ...\n",
    "e2e/tests/_shared.py": "\n",
}


def test_playwright_conventions(tmp_path: Path) -> None:
    _make(tmp_path, PLAYWRIGHT)
    e2e = E2E(
        command="npx playwright test",
        tests_dir="e2e",
        results="junit",
        junit_path="junit.xml",
        example_test="e2e/cart.spec.ts",
    )
    before = _snapshot(tmp_path)
    found = conventions(tmp_path, e2e)
    assert _snapshot(tmp_path) == before
    assert found.runner == "playwright"
    assert found.tests_dir == "e2e"
    assert found.example_test == "e2e/cart.spec.ts"
    assert found.example_content == PLAYWRIGHT["e2e/cart.spec.ts"]
    assert found.naming == "*.spec.ts"
    assert found.existing_tests == ["e2e/cart.spec.ts", "e2e/login.spec.ts"]
    assert found.run_one == "npx playwright test e2e/cart.spec.ts"
    assert "-g" in found.select


def test_pytest_conventions_pick_an_example(tmp_path: Path) -> None:
    _make(tmp_path, PYTEST)
    e2e = E2E(
        command="python -m pytest tests/e2e --junitxml=j.xml",
        tests_dir="tests/e2e",
        results="junit",
        junit_path="j.xml",
    )
    found = conventions(tmp_path, e2e)
    assert found.runner == "pytest"
    assert found.example_test == "tests/e2e/test_cart.py"
    assert found.naming == "test_*.py"
    assert found.existing_tests == ["tests/e2e/test_cart.py", "tests/e2e/test_login.py"]
    assert found.run_one == "python -m pytest tests/e2e --junitxml=j.xml -k test_cart"


def test_custom_runner_conventions(tmp_path: Path) -> None:
    _make(tmp_path, CUSTOM)
    found = conventions(tmp_path, E2E(command="python e2e/run.py", tests_dir="e2e"))
    assert found.runner == "custom"
    assert found.existing_tests == ["e2e/tests/cart_total.py", "e2e/tests/coupon_apply.py"]
    assert found.example_test == "e2e/tests/cart_total.py"
    assert found.naming == "*.py"
    assert found.run_one == "python e2e/run.py cart_total"


def test_tests_dir_from_the_example(tmp_path: Path) -> None:
    _make(tmp_path, PLAYWRIGHT)
    e2e = E2E(command="npx playwright test", example_test="e2e/login.spec.ts")
    found = conventions(tmp_path, e2e)
    assert (found.tests_dir, found.example_test) == ("e2e", "e2e/login.spec.ts")


def test_no_tests_found(tmp_path: Path) -> None:
    found = conventions(tmp_path, E2E(command="npx playwright test", tests_dir="e2e"))
    assert found.tests_dir is None
    assert (found.example_test, found.example_content, found.run_one) == (None, "", None)
    assert (found.naming, found.existing_tests) == (None, [])


def test_example_is_capped_and_redacted(tmp_path: Path) -> None:
    body = "const auth = 'Bearer fakefakefakefake'\n" + "x\n" * 500
    _make(tmp_path, {"e2e/big.spec.ts": body})
    found = conventions(
        tmp_path, E2E(command="npx playwright test", tests_dir="e2e"), content_cap=100
    )
    assert "fakefake" not in found.example_content
    assert REDACTED in found.example_content
    assert found.example_content.endswith("more]")


def test_paths_outside_the_project_are_refused(tmp_path: Path) -> None:
    (tmp_path / "secret.txt").write_text("not for the agent")
    project = tmp_path / "shop"
    project.mkdir()
    e2e = E2E(command="npx playwright test", example_test="../secret.txt")
    with pytest.raises(E2EError, match="outside the project"):
        conventions(project, e2e)


# Fails until fixed.flag exists, as a test does before and after a fix.
FLAKY_RUNNER = """import os, sys
names = sys.argv[1:] or ["cart_total"]
if not os.path.exists("credentials.ok"):
    print("Set the test account first.")
    sys.exit(2)
fixed = os.path.exists("fixed.flag")
for name in names:
    print(f"  {'PASS' if fixed else 'FAIL'}  {name}")
sys.exit(0 if fixed else 1)
"""


def test_prove_fails_then_passes(tmp_path: Path) -> None:
    _make(tmp_path, {"run.py": FLAKY_RUNNER})
    e2e = E2E(command=f"{PYTHON} run.py")

    no_credentials = prove_fails_then_passes(tmp_path, e2e, "coupon_apply", "fail")
    assert (no_credentials.observed, no_credentials.proven) == ("not run", False)

    (tmp_path / "credentials.ok").write_text("")
    before = prove_fails_then_passes(tmp_path, e2e, "coupon_apply", "fail")
    assert (before.observed, before.proven) == ("failed", True)
    assert [t.name for t in before.result.tests] == ["coupon_apply"]
    assert not prove_fails_then_passes(tmp_path, e2e, "coupon_apply", "pass").proven

    (tmp_path / "fixed.flag").write_text("")
    after = prove_fails_then_passes(tmp_path, e2e, "coupon_apply", "pass")
    assert (after.observed, after.proven, after.expected) == ("passed", True, "pass")


def test_prove_with_nothing_matched_is_not_run(tmp_path: Path) -> None:
    e2e = E2E(command=f"{PYTHON} -c pass")
    assert prove_fails_then_passes(tmp_path, e2e, "cart", "pass").observed == "not run"


@pytest.mark.parametrize(("code", "observed"), [(0, "passed"), (1, "failed")])
def test_prove_reads_the_exit_code_without_patterns(
    tmp_path: Path, code: int, observed: str
) -> None:
    # "# pytest" picks a preset with no line patterns, so only the exit code is read.
    e2e = E2E(command=f"{PYTHON} -c 'import sys; sys.exit({code})'  # pytest")
    assert prove_fails_then_passes(tmp_path, e2e, "cart", "pass").observed == observed


def _profile(root: Path, e2e: str = "") -> None:
    _make(root, {".voiceqa/profile.toml": f'[project]\nname = "shop"\n{e2e}'})


def test_check_without_profile_or_e2e(tmp_path: Path) -> None:
    assert check_e2e(tmp_path).status == "ok"
    _profile(tmp_path)
    check = check_e2e(tmp_path)
    assert (check.status, check.detail) == ("ok", "no [e2e] section in the profile")


def test_check_invalid_profile(tmp_path: Path) -> None:
    _profile(tmp_path, "[e2e]\ncommand = ''\n")
    check = check_e2e(tmp_path)
    assert check.status == "warn"
    assert "e2e.command" in check.detail


def test_check_found_and_missing(tmp_path: Path) -> None:
    _profile(tmp_path, '[e2e]\ncommand = "TOKEN=fakefake npx playwright test"\n')
    missing = check_e2e(tmp_path, lambda _: None)
    assert (missing.status, missing.detail) == ("fail", "npx is not on PATH")
    assert "fix [e2e] command" in missing.fix

    not_installed = check_e2e(tmp_path, lambda name: f"/usr/bin/{name}")
    assert not_installed.status == "fail"
    assert "playwright is not installed" in not_installed.detail

    _make(tmp_path, {"node_modules/.bin/playwright": ""})
    ok = check_e2e(tmp_path, lambda name: f"/usr/bin/{name}")
    assert (ok.status, ok.detail) == ("ok", f"TOKEN={REDACTED} npx playwright test")


def test_missing_program_reads_cd_scripts_and_paths(tmp_path: Path) -> None:
    def which(name: str) -> str | None:
        return f"/usr/bin/{name}" if name in {"python", "uv"} else None

    _make(tmp_path, {"web/e2e/run.py": "", "web/e2e/run": "#!/bin/sh\n"})
    assert missing_program(tmp_path, "cd web && python e2e/run.py --watch", which) is None
    assert missing_program(tmp_path, "cd web&&python e2e/gone.py", which) == (
        f"e2e/gone.py does not exist in {(tmp_path / 'web').resolve()}"
    )
    assert "folder" in (missing_program(tmp_path, "cd nowhere && python x.py", which) or "")
    assert missing_program(tmp_path, "uv run python -m pytest e2e", which) is None
    assert "not an executable file" in (
        missing_program(tmp_path, "cd web && ./e2e/run", which) or ""
    )
    (tmp_path / "web" / "e2e" / "run").chmod(0o755)
    assert missing_program(tmp_path, "cd web && ./e2e/run", which) is None
    assert missing_program(tmp_path, "A=1 B=2", which) == "the command is empty"
    assert "cannot read the command" in (missing_program(tmp_path, "python 'open", which) or "")
