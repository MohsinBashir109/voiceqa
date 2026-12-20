import json
import os
import shlex
import sys
import time
from dataclasses import asdict
from pathlib import Path
from urllib.parse import quote

import pytest

from voiceqa.e2e import E2EError, detect_runner, profile_e2e, render, run, with_test
from voiceqa.profile import E2E
from voiceqa.redact import REDACTED, remember_secrets

FIXTURES = Path(__file__).parent / "fixtures" / "e2e"
PYTHON = shlex.quote(sys.executable)


def _script(root: Path, body: str, name: str = "runner.py") -> str:
    (root / name).write_text(body)
    return f"{PYTHON} {name}"


def _printer(root: Path, fixture: str, exit_code: int) -> str:
    """A fake runner that prints a fixture output and exits with the given code."""
    body = (
        "import sys\n"
        f"sys.stdout.write(open({str(FIXTURES / fixture)!r}, encoding='utf-8').read())\n"
        f"sys.exit({exit_code})\n"
    )
    return _script(root, body)


@pytest.mark.parametrize(
    ("command", "runner"),
    [
        ("npx playwright test", "playwright"),
        (
            "cd web && PLAYWRIGHT_JUNIT_OUTPUT_NAME=x npx playwright test --reporter=junit",
            "playwright",
        ),
        ("npx cypress run", "cypress"),
        ("uv run python -m pytest e2e --junitxml=x.xml", "pytest"),
        ("python e2e/run_pytest_like.py", "custom"),
        ("bash e2e/run.sh", "custom"),
    ],
)
def test_detect_runner(command: str, runner: str) -> None:
    assert detect_runner(command) == runner


def test_select_playwright_by_title_or_file() -> None:
    assert with_test("npx playwright test", "cart (total) $5") == (
        "npx playwright test -g 'cart \\(total\\) \\$5'"
    )
    assert with_test("npx playwright test", "e2e/cart.spec.ts") == (
        "npx playwright test e2e/cart.spec.ts"
    )
    assert with_test("npx playwright test", "cart.spec.ts:14") == (
        "npx playwright test cart.spec.ts:14"
    )


def test_select_pytest_by_keyword() -> None:
    command = "python -m pytest e2e --junitxml=x.xml"
    assert with_test(command, "test_total") == f"{command} -k test_total"
    assert with_test(command, "e2e/test_cart.py") == f"{command} -k test_cart"
    assert with_test(command, "e2e/test_cart.py::TestTotals::test_total") == (
        f"{command} -k 'test_cart and TestTotals and test_total'"
    )


def test_select_cypress_by_spec() -> None:
    assert with_test("cd web && npx cypress run", "web/cypress/e2e/cart.cy.js") == (
        "cd web && npx cypress run --spec cypress/e2e/cart.cy.js"
    )
    assert with_test("npx cypress run", "cypress/e2e/cart.cy.js") == (
        "npx cypress run --spec cypress/e2e/cart.cy.js"
    )
    with pytest.raises(E2EError, match="spec file"):
        with_test("npx cypress run", "adds an item")


def test_select_custom_appends_quoted_name() -> None:
    assert with_test("python e2e/run.py", "cart_total") == "python e2e/run.py cart_total"
    assert with_test("python e2e/run.py", "a; rm -rf x") == "python e2e/run.py 'a; rm -rf x'"


@pytest.mark.parametrize("name", ["", "  ", "--watch"])
def test_select_rejects_empty_and_flags(name: str) -> None:
    with pytest.raises(E2EError, match="must not be empty"):
        with_test("python e2e/run.py", name)


def test_custom_runner_failures_and_artifacts(tmp_path: Path) -> None:
    result = run(tmp_path, E2E(command=_printer(tmp_path, "output-custom.txt", 1)))
    assert not result.ok
    assert result.exit_code == 1
    assert (result.runner, result.adapter) == ("custom", "command")
    assert result.error == ""
    assert (result.totals.passed, result.totals.failures) == (2, 2)
    assert [f.name for f in result.failures] == ["coupon_apply", "report_export"]
    assert "/work/shop/e2e/artifacts/2026-12-01T10-00-00/trace.zip" in result.artifacts
    assert "2/4 passed." in result.output
    text = render(result)
    assert text.startswith("FAIL  2 passed, 2 failed")
    assert "  failed  coupon_apply" in text
    assert "      expected total 38.00, saw 40.00" in text
    assert "Artifacts:" in text


def test_custom_runner_passing(tmp_path: Path) -> None:
    body = "print('  PASS  cart_total — totals')\nprint('  PASS  login')\n"
    result = run(tmp_path, E2E(command=_script(tmp_path, body)))
    assert result.ok
    assert [t.name for t in result.tests] == ["cart_total", "login"]
    assert render(result).startswith("PASS  2 passed, 0 failed")


def test_exit_without_failures_means_the_tests_did_not_run(tmp_path: Path) -> None:
    body = "import sys\nprint('Set E2E_USER and E2E_PASSWORD first.')\nsys.exit(2)\n"
    result = run(tmp_path, E2E(command=_script(tmp_path, body)))
    assert not result.ok
    assert result.exit_code == 2
    assert "exited 2 but reported no failing test" in result.error
    assert "Set E2E_USER" in render(result)


def test_profile_patterns_replace_the_preset(tmp_path: Path) -> None:
    body = "print('ok cart')\nprint('PASS ignored')\n"
    e2e = E2E(command=_script(tmp_path, body), pass_pattern=r"^ok (?P<name>\w+)")
    assert [t.name for t in run(tmp_path, e2e).tests] == ["cart"]


@pytest.mark.parametrize(
    ("exit_code", "ok", "error"),
    [(0, True, ""), (1, False, ""), (3, False, "exited 3; did the tests run?")],
)
def test_exit_code_only(tmp_path: Path, exit_code: int, ok: bool, error: str) -> None:
    # The comment makes the runner pytest, whose preset reads JUnit and has no line patterns.
    command = _script(tmp_path, f"import sys\nsys.exit({exit_code})\n") + "  # pytest"
    result = run(tmp_path, E2E(command=command, results="command"))
    assert result.adapter == "exit code"
    assert (result.ok, result.error, result.tests) == (ok, error, [])


def test_timeout_stops_the_whole_process_group(tmp_path: Path) -> None:
    body = "import time\nprint('started', flush=True)\ntime.sleep(60)\n"
    child = tmp_path / "child.py"
    child.write_text(body)
    command = f"{PYTHON} child.py & {PYTHON} child.py; wait"
    began = time.monotonic()
    # Long enough for a loaded machine to start both children; they sleep 60s.
    result = run(tmp_path, E2E(command=command), timeout=3)
    assert time.monotonic() - began < 15
    assert result.timed_out
    assert result.exit_code is None
    assert not result.ok
    assert result.error == "stopped after the 3s timeout"
    assert "started" in result.output


def test_output_is_capped_from_the_end(tmp_path: Path) -> None:
    body = "for i in range(1000):\n    print(f'line {i:04d}')\n"
    result = run(tmp_path, E2E(command=_script(tmp_path, body)), output_cap=200)
    assert result.ok
    assert result.output.startswith("[... ")
    assert result.output.endswith("line 0999")
    assert len(result.output) < 260


def test_output_and_command_are_redacted(tmp_path: Path) -> None:
    body = (
        "print('Authorization: Bearer fakefakefakefake')\n"
        "print('signed in with password=fakepass')\n"
        "print('\\x1b[32mdone\\x1b[0m')\n"
    )
    command = "API_TOKEN=fakefakefake " + _script(tmp_path, body)
    result = run(tmp_path, E2E(command=command))
    assert "fakefake" not in result.output
    assert "fakepass" not in result.output
    assert f"password={REDACTED}" in result.output
    assert result.output.endswith("done")
    assert result.command.startswith(f"API_TOKEN={REDACTED} ")


def _junit_writer(root: Path, fixture: str, target: str, exit_code: int) -> str:
    body = (
        "import shutil, sys\n"
        f"shutil.copy({str(FIXTURES / fixture)!r}, {target!r})\n"
        f"sys.exit({exit_code})\n"
    )
    return _script(root, body)


def test_junit_results(tmp_path: Path) -> None:
    command = _junit_writer(tmp_path, "junit-playwright.xml", "junit.xml", 1)
    result = run(tmp_path, E2E(command=command, results="junit", junit_path="junit.xml"))
    assert (result.adapter, result.ok, result.error) == ("junit", False, "")
    assert result.totals.failures == 1
    assert result.artifacts[:2] == [
        "test-results/cart-shows-the-total-chromium/test-failed-1.png",
        "test-results/cart-shows-the-total-chromium/trace.zip",
    ]


def test_junit_glob_reads_every_fresh_file(tmp_path: Path) -> None:
    (tmp_path / "results").mkdir()
    body = (
        "import shutil\n"
        f"shutil.copy({str(FIXTURES / 'junit-cypress-cart.xml')!r}, 'results/a.xml')\n"
        f"shutil.copy({str(FIXTURES / 'junit-cypress-login.xml')!r}, 'results/b.xml')\n"
    )
    stale = tmp_path / "results" / "old.xml"
    stale.write_text((FIXTURES / "junit-pytest.xml").read_text())
    os.utime(stale, (time.time() - 3600, time.time() - 3600))
    e2e = E2E(command=_script(tmp_path, body), results="junit", junit_path="results/*.xml")
    result = run(tmp_path, e2e)
    assert result.totals.tests == 3
    assert result.error == ""
    assert not result.ok
    assert result.failures[0].file == "cypress/e2e/cart.cy.js"


def test_junit_stale_or_missing_is_an_error(tmp_path: Path) -> None:
    stale = tmp_path / "junit.xml"
    stale.write_text((FIXTURES / "junit-playwright.xml").read_text())
    os.utime(stale, (time.time() - 3600, time.time() - 3600))
    e2e = E2E(command=f"{PYTHON} -c pass", results="junit", junit_path="junit.xml")
    result = run(tmp_path, e2e)
    assert not result.ok
    assert result.error == "no JUnit results written to junit.xml by this run"
    assert result.tests == []


def test_junit_absolute_path(tmp_path: Path) -> None:
    target = tmp_path / "out" / "junit.xml"
    target.parent.mkdir()
    command = _junit_writer(tmp_path, "junit-cypress-login.xml", str(target), 0)
    result = run(tmp_path, E2E(command=command, results="junit", junit_path=str(target)))
    assert result.ok
    assert result.totals.passed == 1


def test_malformed_junit_is_an_error(tmp_path: Path) -> None:
    command = _junit_writer(tmp_path, "junit-malformed.xml", "junit.xml", 1)
    result = run(tmp_path, E2E(command=command, results="junit", junit_path="junit.xml"))
    assert not result.ok
    assert "not readable JUnit XML" in result.error


def test_real_pytest_writes_junit_and_selects_one_test(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_cart.py").write_text(
        "def test_adds_item():\n    assert True\n\n\ndef test_total():\n    assert 40 == 42\n"
    )
    command = f"{PYTHON} -m pytest tests -p no:cacheprovider -q --junitxml=out/junit.xml"
    e2e = E2E(command=command, results="junit", junit_path="out/junit.xml")

    everything = run(tmp_path, e2e)
    assert (everything.exit_code, everything.runner) == (1, "pytest")
    assert [f.name for f in everything.failures] == ["test_total"]
    assert everything.failures[0].file == "tests/test_cart.py"
    assert "assert 40 == 42" in everything.failures[0].message

    one = run(tmp_path, e2e, test="test_adds_item")
    assert one.ok
    assert [t.name for t in one.tests] == ["test_adds_item"]

    nothing = run(tmp_path, e2e, test="test_missing")
    assert not nothing.ok
    assert nothing.exit_code == 5
    assert "reported no failing test" in nothing.error


def test_run_needs_a_directory(tmp_path: Path) -> None:
    with pytest.raises(E2EError, match="is not a directory"):
        run(tmp_path / "missing", E2E(command="true"))


def test_profile_e2e(tmp_path: Path) -> None:
    with pytest.raises(E2EError, match="cannot read"):
        profile_e2e(tmp_path)
    profile = tmp_path / ".voiceqa" / "profile.toml"
    profile.parent.mkdir()
    profile.write_text('[project]\nname = "shop"\n')
    with pytest.raises(E2EError, match=r"has no \[e2e\] section"):
        profile_e2e(tmp_path)
    profile.write_text('[project]\nname = "shop"\n\n[e2e]\ncommand = "npx playwright test"\n')
    assert profile_e2e(tmp_path).command == "npx playwright test"


def test_credentials_reach_only_the_subprocess_and_are_masked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", "/kept/path")
    monkeypatch.delenv("SHOP_PW", raising=False)
    helpers = tmp_path / "helpers"
    helpers.mkdir()
    (helpers / "shop_creds.py").write_text("LOADED = True\n")
    body = (
        "import os, sys\n"
        "import shop_creds\n"
        "print('set' if os.environ.get('SHOP_PW') else 'unset')\n"
        "print('first' if sys.path[1] == os.environ['PYTHONPATH'].split(os.pathsep)[0] else 'no')\n"
        "print(os.environ['PYTHONPATH'].split(os.pathsep)[-1])\n"
        "print('  FAIL  login — got', os.environ['SHOP_PW'])\n"
        "sys.exit(1)\n"
    )
    result = run(
        tmp_path,
        E2E(command=_script(tmp_path, body)),
        env={"SHOP_PW": "hunter2 secret"},
        pythonpath=[str(helpers)],
    )
    lines = result.output.splitlines()
    assert lines[:3] == ["set", "first", "/kept/path"]
    assert "hunter2" not in result.output
    assert REDACTED in lines[3]
    assert "SHOP_PW" not in os.environ
    assert os.environ["PYTHONPATH"] == "/kept/path"


PLANTED = "Pl4nted-s3cret!"


def test_remembered_and_given_values_never_reach_the_result(tmp_path: Path) -> None:
    remember_secrets([PLANTED])
    encoded = quote(PLANTED, safe="")
    xml = (
        f'<testsuite name="s" file="e2e/{encoded}.spec.ts">'
        f'<testcase name="login as {PLANTED}" classname="c">'
        f'<failure message="typed {PLANTED}">got Given-pw-42 back</failure>'
        f"<system-out>[[ATTACHMENT|test-results/{encoded}/shot.png]]</system-out>"
        "</testcase></testsuite>"
    )
    junit = tmp_path / "junit.xml"
    body = (
        "import os, sys\n"
        f"open('junit.xml', 'w').write({xml!r})\n"
        f"print('artifacts: out/{encoded}/trace.zip')\n"
        f"print('typed {PLANTED} then', os.environ['SHOP_PW'])\n"
        "sys.exit(1)\n"
    )
    result = run(
        tmp_path,
        E2E(command=_script(tmp_path, body), results="junit", junit_path="junit.xml"),
        env={"SHOP_PW": "Given-pw-42"},
    )

    assert result.totals.failures == 1
    shown = json.dumps(asdict(result)) + render(result)
    for value in (PLANTED, encoded, "Given-pw-42"):
        assert value not in shown, value
    assert result.failures[0].name == f"login as {REDACTED}"
    assert f"test-results/{REDACTED}/shot.png" in result.artifacts
    # The project's own files are evidence it owns: voiceqa leaves them as written.
    assert PLANTED in junit.read_text()


def _output_writer(root: Path, fixture: str, exit_code: int = 0) -> str:
    """A fake runner that copies a JUnit fixture to the path it is given and prints that path."""
    body = (
        "import shutil, sys\n"
        f"shutil.copy({str(FIXTURES / fixture)!r}, sys.argv[1])\n"
        "print('wrote', sys.argv[1])\n"
        f"sys.exit({exit_code})\n"
    )
    return _script(root, body, "writer.py")


def test_output_is_a_temporary_file_removed_after_reading(tmp_path: Path) -> None:
    command = _output_writer(tmp_path, "junit-cypress-login.xml") + " {output}"
    result = run(tmp_path, E2E(command=command, results="junit"))
    assert (result.adapter, result.ok, result.totals.passed) == ("junit", True, 1)
    written = Path(result.output.split("wrote ", 1)[1].strip())
    assert not written.is_relative_to(tmp_path)
    assert not written.parent.exists()  # removed once read
    assert sorted(p.name for p in tmp_path.iterdir()) == ["writer.py"]


def test_output_goes_to_the_file_voiceqa_names(tmp_path: Path) -> None:
    project, target = tmp_path / "project", tmp_path / "run" / "e2e" / "junit-001.xml"
    project.mkdir()
    target.parent.mkdir(parents=True)
    command = _output_writer(project, "junit-playwright.xml", 1) + " {output}"
    result = run(project, E2E(command=command, results="junit"), junit_file=target)
    assert result.totals.failures == 1
    assert target.is_file()
    assert sorted(p.name for p in project.iterdir()) == ["writer.py"]


def test_the_old_in_project_junit_path_is_redirected_out_of_the_project(tmp_path: Path) -> None:
    (tmp_path / "web").mkdir()
    writer = _output_writer(tmp_path / "web", "junit-cypress-login.xml")
    command = f"cd web && {writer} ../.voiceqa/runs/e2e-junit.xml"
    e2e = E2E(command=command, results="junit", junit_path=".voiceqa/runs/e2e-junit.xml")
    result = run(tmp_path, e2e, test="login")
    assert (result.ok, result.totals.passed, result.error) == (True, 1, "")
    assert ".voiceqa" not in result.output
    assert not (tmp_path / ".voiceqa").exists()
