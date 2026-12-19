"""E2E results: the models and the two adapters, JUnit XML and command output lines."""

import re
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import takewhile
from pathlib import Path
from typing import Literal

from voiceqa.redact import REDACTED, is_secret_key, redact_text

Status = Literal["passed", "failed", "error", "skipped"]
Adapter = Literal["junit", "command", "exit code"]

MESSAGE_CAP = 2000
SNIPPET_CAP = 1000
_MESSAGE_LINES = 20

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_ASSIGNMENT = re.compile(r"\b([A-Za-z_][\w-]*)([\"']?\s*[=:]\s*[\"']?)([^\s\"',;}]+)")
_JS_TEST_FILE = re.compile(r"\.(?:spec|test|cy)\.[cm]?[jt]sx?$")
_ATTACHMENT = re.compile(r"\[\[ATTACHMENT\|([^\]]+)\]\]")
_ARTIFACT = re.compile(r"[\w.~/-]*/[\w.-]+\.(?:png|jpe?g|webm|mp4|zip|har|html|log)\b")
_ARTIFACT_DIR = re.compile(r"\bartifacts?\s*:\s*(\S*/\S*)", re.IGNORECASE)


class E2EError(Exception):
    """A run that cannot start or whose results cannot be read."""


@dataclass(frozen=True)
class E2ETest:
    name: str
    status: Status
    file: str | None = None
    time: float | None = None
    message: str = ""
    output: str = ""


@dataclass(frozen=True)
class Totals:
    tests: int
    passed: int
    failures: int
    errors: int
    skipped: int


@dataclass
class E2EResult:
    ok: bool
    exit_code: int | None
    runner: str
    adapter: Adapter
    command: str
    tests: list[E2ETest]
    duration: float
    output: str = ""
    artifacts: list[str] = field(default_factory=list)
    timed_out: bool = False
    error: str = ""
    totals: Totals = field(init=False)
    failures: list[E2ETest] = field(init=False)

    def __post_init__(self) -> None:
        count = Counter(t.status for t in self.tests)
        self.totals = Totals(
            len(self.tests), count["passed"], count["failed"], count["error"], count["skipped"]
        )
        self.failures = [t for t in self.tests if t.status in ("failed", "error")]


def scrub(text: str) -> str:
    """Strip terminal colours and redact secrets, including `name=value` pairs."""

    def mask(m: re.Match[str]) -> str:
        return f"{m[1]}{m[2]}{REDACTED}" if is_secret_key(m[1]) else m[0]

    return _ASSIGNMENT.sub(mask, redact_text(_ANSI.sub("", text)))


def cap(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + f"\n[... {len(text) - limit} more]"


def artifact_paths(text: str) -> list[str]:
    """Screenshots, traces, videos, reports and artifact folders the output mentions."""
    found = [m[1] for m in _ARTIFACT_DIR.finditer(text)] + _ARTIFACT.findall(text)
    return list(dict.fromkeys(p.rstrip(".,;:)") for p in found))


def parse_junit(paths: Iterable[Path]) -> tuple[list[E2ETest], list[str]]:
    """Tests and attachment paths from JUnit XML files."""
    tests: list[E2ETest] = []
    attachments: list[str] = []
    for path in paths:
        try:
            root = ET.parse(path).getroot()
        except (ET.ParseError, OSError) as exc:
            raise E2EError(f"{path}: not readable JUnit XML: {exc}") from None
        # Cypress's junit reporter names the spec file only on its first suite.
        spec_file = next((s.get("file") for s in root.iter("testsuite") if s.get("file")), None)
        for suite in root.iter("testsuite"):
            for case in suite.findall("testcase"):
                tests.append(_junit_case(case, suite, spec_file))
                out = case.findtext("system-out") or ""
                attachments += _ATTACHMENT.findall(out)
    return tests, attachments


def _junit_case(case: ET.Element, suite: ET.Element, spec_file: str | None) -> E2ETest:
    status: Status = "passed"
    message = ""
    outcomes: tuple[tuple[str, Status], ...] = (
        ("failure", "failed"),
        ("error", "error"),
        ("skipped", "skipped"),
    )
    for tag, outcome in outcomes:
        node = case.find(tag)
        if node is not None:
            status = outcome
            parts = (node.get("message", ""), node.text or "")
            message = "\n".join(p.strip() for p in parts if p.strip())
            break
    output = "\n".join(
        text.strip() for tag in ("system-out", "system-err") if (text := case.findtext(tag))
    )
    try:
        seconds: float | None = float(case.get("time", ""))
    except ValueError:
        seconds = None
    return E2ETest(
        name=case.get("name", ""),
        status=status,
        file=case.get("file") or suite.get("file") or spec_file or _file_of(case, suite),
        time=seconds,
        message=cap(scrub(message), MESSAGE_CAP),
        output=cap(scrub(output), SNIPPET_CAP),
    )


def _file_of(case: ET.Element, suite: ET.Element) -> str | None:
    classname = case.get("classname", "")
    if "/" in classname or _JS_TEST_FILE.search(classname):
        return classname
    if suite.get("name") == "pytest" and classname:
        # "e2e.test_cart.TestTotals" is module e2e/test_cart.py; classes start upper case.
        modules = list(takewhile(lambda part: not part[:1].isupper(), classname.split(".")))
        return "/".join(modules) + ".py" if modules else None
    return None


def parse_lines(
    lines: Iterable[str], pass_pattern: str | None, fail_pattern: str | None
) -> list[E2ETest]:
    """Tests from output lines; a name is the `name` group, the first group or the whole line."""
    passed = re.compile(pass_pattern) if pass_pattern else None
    failed = re.compile(fail_pattern) if fail_pattern else None
    status: dict[str, Status] = {}
    messages: dict[str, list[str]] = {}
    current: str | None = None
    indent = 0
    for line in lines:
        match = failed.search(line) if failed else None
        outcome: Status = "failed"
        if match is None and passed:
            match = passed.search(line)
            outcome = "passed"
        if match:
            name = _name(match, line)
            status[name] = outcome
            messages[name] = []
            current = name if outcome == "failed" else None
            indent = len(line) - len(line.lstrip())
        # Lines indented under a failure are its message; a retried name keeps its last status.
        elif current and line.strip() and len(line) - len(line.lstrip()) > indent:
            if len(messages[current]) < _MESSAGE_LINES:
                messages[current].append(line.strip())
        else:
            current = None
    return [
        E2ETest(name, outcome, message=cap("\n".join(messages[name]), MESSAGE_CAP))
        for name, outcome in status.items()
    ]


def _name(match: re.Match[str], line: str) -> str:
    if "name" in match.re.groupindex and match["name"]:
        return match["name"].strip()
    if match.re.groups and match[1]:
        return match[1].strip()
    return line.strip()
