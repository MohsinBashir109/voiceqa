"""The bug report model and its one markdown rendering."""

import re
from pathlib import Path, PurePosixPath

from pydantic import BaseModel, ConfigDict, Field, field_validator

_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class BugError(Exception):
    """A bug report that cannot be written or filed; the message says how to fix it."""


class BugReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    summary: str
    steps: list[str] = Field(min_length=1)
    expected: str
    actual: str
    environment: str
    run_id: str
    evidence: list[str] = []
    regression_test: str | None = None

    @field_validator("title")
    @classmethod
    def _one_line(cls, value: str) -> str:
        if "\n" in value or "\r" in value:
            raise ValueError("must be one line")
        return value.strip()

    @field_validator("run_id")
    @classmethod
    def _safe_run_id(cls, value: str) -> str:
        if not _RUN_ID.match(value):
            raise ValueError("letters, digits, dot, dash and underscore only")
        return value

    @field_validator("evidence")
    @classmethod
    def _inside_run_folder(cls, paths: list[str]) -> list[str]:
        for path in paths:
            pure = PurePosixPath(path)
            if pure.is_absolute() or ".." in pure.parts or "\\" in path:
                raise ValueError(f"{path!r} must be relative to the run folder")
        return paths


def to_markdown(report: BugReport) -> str:
    steps = "\n".join(f"{n}. {step}" for n, step in enumerate(report.steps, 1))
    lines = [
        f"# {report.title}",
        "",
        report.summary,
        "",
        "## Steps to reproduce",
        "",
        steps,
        "",
        "## Expected",
        "",
        report.expected,
        "",
        "## Actual",
        "",
        report.actual,
        "",
        "## Environment",
        "",
        report.environment,
        "",
        "## Evidence",
        "",
        f"Run `{report.run_id}`, files in its run folder (`voiceqa runs show {report.run_id}`):",
        "",
    ]
    lines += [f"- `{path}`" for path in report.evidence] or ["- none"]
    if report.regression_test:
        lines += ["", "## Regression test", "", f"`{report.regression_test}`"]
    return "\n".join(lines) + "\n"


def read_title(path: Path) -> str:
    """The title of a report file: its first `# ` heading."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BugError(f"{path}: cannot read: {exc.strerror}") from None
    for line in text.splitlines():
        if line.startswith("# ") and line[2:].strip():
            return line[2:].strip()
    raise BugError(f"{path}: no title; the report must start with a '# ' heading")
