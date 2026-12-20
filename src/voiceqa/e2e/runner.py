"""Run the project's e2e command and read its results with the profile's adapter."""

import contextlib
import os
import re
import shlex
import signal
import subprocess
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import IO, Literal

from voiceqa.e2e.results import (
    E2EError,
    E2EResult,
    E2ETest,
    artifact_paths,
    parse_junit,
    parse_lines,
    scrub,
)
from voiceqa.profile import E2E, ProfileError, load
from voiceqa.redact import redact_text, remember_secrets

Runner = Literal["playwright", "pytest", "cypress", "custom"]

TIMEOUT = 20 * 60.0
OUTPUT_CAP = 50_000
PROFILE_FILE = Path(".voiceqa") / "profile.toml"
_READ_LIMIT = 20_000_000
_KILL_GRACE = 5.0
_PATH_LIKE = re.compile(r"/|\.(?:[cm]?[jt]sx?|py)(?::\d+)*$")
_CD_PREFIX = re.compile(r"^\s*cd\s+(\S+)\s*&&\s*")
OUTPUT = "{output}"
# What older `voiceqa init` wrote; runs no longer go in the project, so voiceqa picks the file.
LEGACY_JUNIT = ".voiceqa/runs/e2e-junit.xml"
_LEGACY_IN_COMMAND = re.compile(r"(?:\.\./)*\.voiceqa/runs/e2e-junit\.xml")


@dataclass(frozen=True)
class Preset:
    results: Literal["junit", "command"]
    select: str
    pass_pattern: str | None = None
    fail_pattern: str | None = None


# "  FAIL  cart_total — Cart totals add up": the name, then an optional dashed label.
_NAME_THEN_LABEL = r"\s+(?P<name>.+?)(?:\s+[-\u2013\u2014]\s.*)?\s*$"

PRESETS: dict[Runner, Preset] = {
    "playwright": Preset("junit", "a spec file path, or a test title (passed to -g)"),
    "pytest": Preset("junit", "a test name or node id (passed to -k)"),
    # Rows of the run summary table: "│ ✔  cart.cy.js  00:02  2  2  -  -  - │".
    "cypress": Preset(
        "command",
        "a spec file path (passed to --spec)",
        r"│\s+[✔√]\s+(?P<name>\S+)",
        r"│\s+[✖\u00d7]\s+(?P<name>\S+)",
    ),
    "custom": Preset(
        "command",
        "the test's name, appended to the command",
        r"^\s*PASS" + _NAME_THEN_LABEL,
        r"^\s*FAIL" + _NAME_THEN_LABEL,
    ),
}


def detect_runner(command: str) -> Runner:
    if re.search(r"\bplaywright\s+test\b", command):
        return "playwright"
    if re.search(r"\bcypress\s+run\b", command):
        return "cypress"
    if re.search(r"\bpytest\b", command):
        return "pytest"
    return "custom"


def patterns(e2e: E2E) -> tuple[str | None, str | None]:
    """The profile's patterns if it sets any, else the runner preset's."""
    if e2e.pass_pattern or e2e.fail_pattern:
        return e2e.pass_pattern, e2e.fail_pattern
    preset = PRESETS[detect_runner(e2e.command)]
    return preset.pass_pattern, preset.fail_pattern


def with_test(command: str, test: str) -> str:
    """The command narrowed to one test, in the way its runner selects tests."""
    if not test.strip() or test.startswith("-"):
        raise E2EError("a test name must not be empty or start with '-'")
    runner = detect_runner(command)
    if runner == "playwright":
        arg = (
            shlex.quote(test) if _PATH_LIKE.search(test) else f"-g {shlex.quote(_js_escape(test))}"
        )
    elif runner == "pytest":
        arg = f"-k {shlex.quote(_pytest_keywords(test))}"
    elif runner == "cypress":
        if not _PATH_LIKE.search(test):
            raise E2EError("Cypress selects tests by spec file; pass the spec's path")
        arg = f"--spec {shlex.quote(_from_runner_dir(command, test))}"
    else:
        arg = shlex.quote(test)
    return f"{command} {arg}"


def _js_escape(text: str) -> str:
    # -g is a JavaScript regular expression; a title is matched literally.
    return re.sub(r"[.*+?^${}()|[\]\\/]", r"\\\g<0>", text)


def _pytest_keywords(test: str) -> str:
    # The profile's command already names the test folder, so a path argument would run it all.
    if "::" not in test and not test.endswith(".py"):
        return test
    file, _, rest = test.partition("::")
    return " and ".join([Path(file).stem, *(p for p in rest.split("::") if p)])


def _from_runner_dir(command: str, path: str) -> str:
    cd = _CD_PREFIX.match(command)
    prefix = cd[1].rstrip("/") + "/" if cd else ""
    return path.removeprefix(prefix) if prefix else path


def profile_e2e(project_dir: Path) -> E2E:
    try:
        profile = load(project_dir / PROFILE_FILE)
    except ProfileError as exc:
        raise E2EError(str(exc)) from None
    if profile.e2e is None:
        raise E2EError(f"{project_dir / PROFILE_FILE} has no [e2e] section")
    return profile.e2e


def run(
    project_dir: Path,
    e2e: E2E,
    *,
    test: str | None = None,
    timeout: float = TIMEOUT,
    output_cap: int = OUTPUT_CAP,
    env: Mapping[str, str] | None = None,
    pythonpath: Sequence[str] = (),
    junit_file: Path | None = None,
) -> E2EResult:
    """Run the e2e command in the project folder and read its results.

    `env` holds credential values: they reach only the subprocess and are masked in its output,
    and in everything voiceqa keeps after it, as remembered secrets. `{output}` in the command
    becomes `junit_file` (the open run's folder), else a temporary file removed after reading.
    """
    root = project_dir.resolve()
    if not root.is_dir():
        raise E2EError(f"{project_dir} is not a directory")
    command = e2e.command if test is None else with_test(e2e.command, test)
    junit_path = e2e.junit_path
    if e2e.results == "junit" and junit_path == LEGACY_JUNIT:
        command = _LEGACY_IN_COMMAND.sub(OUTPUT, command)
    if e2e.results == "junit" and OUTPUT in command:
        with tempfile.TemporaryDirectory(prefix="voiceqa-e2e-") as scratch:
            target = junit_file or Path(scratch) / "junit.xml"
            command = command.replace(OUTPUT, shlex.quote(str(target)))
            return _run(root, e2e, command, str(target), timeout, output_cap, env, pythonpath)
    return _run(root, e2e, command, junit_path, timeout, output_cap, env, pythonpath)


def _run(
    root: Path,
    e2e: E2E,
    command: str,
    junit_path: str | None,
    timeout: float,
    output_cap: int,
    env: Mapping[str, str] | None,
    pythonpath: Sequence[str],
) -> E2EResult:
    remember_secrets((env or {}).values())
    # Playwright's HTML reporter otherwise serves the report and waits for Ctrl+C on failure.
    run_env = {**os.environ, **(env or {}), "PW_TEST_HTML_REPORT_OPEN": "never"}
    if pythonpath:
        existing = run_env.get("PYTHONPATH")
        run_env["PYTHONPATH"] = os.pathsep.join([*pythonpath, existing] if existing else pythonpath)
    started, clock = time.time(), time.monotonic()
    with tempfile.TemporaryFile() as out:
        proc = subprocess.Popen(
            command,
            shell=True,
            cwd=root,
            env=run_env,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        exit_code: int | None
        try:
            exit_code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _stop(proc)
            exit_code = None
        duration = time.monotonic() - clock
        text = _read_tail(out)

    lines = text.splitlines()
    artifacts = artifact_paths(text)
    tests: list[E2ETest] = []
    error = ""
    pass_pattern, fail_pattern = patterns(e2e)
    adapter: Literal["junit", "command", "exit code"]
    if e2e.results == "junit" and junit_path:
        adapter = "junit"
        files = _fresh(root, junit_path, since=started)
        if not files:
            error = f"no JUnit results written to {junit_path} by this run"
        else:
            try:
                tests, attachments = parse_junit(files)
                artifacts = list(dict.fromkeys([*attachments, *artifacts]))
            except E2EError as exc:
                error = str(exc)
    elif pass_pattern or fail_pattern:
        adapter = "command"
        tests = parse_lines(lines, pass_pattern, fail_pattern)
    else:
        adapter = "exit code"
    tests = [
        replace(
            t,
            name=redact_text(t.name),
            file=t.file and redact_text(t.file),
            message=redact_text(t.message),
            output=redact_text(t.output),
        )
        for t in tests
    ]
    # Only the listed paths are masked: the project's own artifact files are never rewritten.
    artifacts = [redact_text(a) for a in artifacts]

    result = E2EResult(
        ok=False,
        exit_code=exit_code,
        runner=detect_runner(e2e.command),
        adapter=adapter,
        command=scrub(command),
        tests=tests,
        duration=round(duration, 2),
        output=_last(lines, output_cap),
        artifacts=artifacts,
        timed_out=exit_code is None,
        error=redact_text(error),
    )
    if exit_code is None:
        result.error = f"stopped after the {timeout:g}s timeout"
    elif exit_code != 0 and not result.failures and not result.error:
        # Without test names, exit 1 means failed tests; any other code means the run broke.
        if adapter != "exit code":
            result.error = f"exited {exit_code} but reported no failing test; did the tests run?"
        elif exit_code != 1:
            result.error = f"exited {exit_code}; did the tests run?"
    result.ok = exit_code == 0 and not result.failures and not result.error
    return result


def _stop(proc: subprocess.Popen[bytes]) -> None:
    # The shell's children (browsers, dev servers) share its process group. macOS answers EPERM,
    # not ESRCH, when only zombies are left in the group.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=_KILL_GRACE)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()


def _read_tail(out: IO[bytes]) -> str:
    # A runaway output is read from its end; the first, partial line is dropped.
    size = out.seek(0, os.SEEK_END)
    out.seek(max(0, size - _READ_LIMIT))
    text = out.read().decode("utf-8", "replace")
    if size > _READ_LIMIT:
        text = text.partition("\n")[2]
    return scrub(text)


def _fresh(root: Path, junit_path: str, since: float) -> list[Path]:
    # A file older than this run is a previous run's results.
    pattern = Path(junit_path)
    paths = [pattern] if pattern.is_absolute() else sorted(root.glob(junit_path))
    return [p for p in paths if p.is_file() and p.stat().st_mtime >= since - 1]


def _last(lines: list[str], limit: int) -> str:
    kept: list[str] = []
    size = 0
    for line in reversed(lines):
        size += len(line) + 1
        if size > limit:
            kept.append(f"[... {len(lines) - len(kept)} earlier lines cut]")
            break
        kept.append(line)
    return "\n".join(reversed(kept))


def render(result: E2EResult) -> str:
    t = result.totals
    lines = [
        f"{'PASS' if result.ok else 'FAIL'}  {t.passed} passed, {t.failures} failed, "
        f"{t.errors} errors, {t.skipped} skipped in {result.duration:g}s "
        f"({result.runner}, {result.adapter}, exit {result.exit_code})"
    ]
    if result.error:
        lines.append(f"  {result.error}")
    for failure in result.failures:
        where = f"  ({failure.file})" if failure.file else ""
        lines.append(f"  {failure.status}  {failure.name}{where}")
        lines += [f"      {line}" for line in failure.message.splitlines()[:5]]
    if result.artifacts:
        lines += ["Artifacts:", *(f"  {a}" for a in result.artifacts)]
    if not result.ok and not result.failures:
        lines += ["Last output:", *(f"  {line}" for line in result.output.splitlines()[-20:])]
    return "\n".join(lines)
