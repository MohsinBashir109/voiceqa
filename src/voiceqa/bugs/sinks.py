"""Where bug reports go: a markdown file (always), GitHub Issues, or the project's own command.

Posting is an outward action: `file_github` and `file_command` return the plan unless called
with `confirmed=True`, and `dry_run=True` wins over that.
"""

import re
import shlex
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from voiceqa.bugs.report import BugError, BugReport, read_title, to_markdown
from voiceqa.profile import Bugs
from voiceqa.redact import redact_text

BUGS_DIR = Path(".voiceqa") / "bugs"
POST_TIMEOUT = 120
GH_INSTALL = "Install it from https://cli.github.com, then run: gh auth login"

Sink = Literal["markdown", "github", "command"]
_PLACEHOLDER = re.compile(r"\{(title|report)\}")


@dataclass(frozen=True)
class SinkResult:
    sink: Sink
    done: bool  # False: a plan; nothing was written, run or posted
    path: Path | None = None
    argv: list[str] | None = None
    output: str = ""


def _slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60].rstrip("-") or "bug"


def _bugs_dir(project: Path) -> Path:
    folder = project / BUGS_DIR
    for part in (project / ".voiceqa", folder):
        if part.is_symlink():
            raise BugError(f"{part} is a symlink; bug reports are kept only inside the project")
    return folder


def write_markdown(report: BugReport, project: Path, *, dry_run: bool = False) -> SinkResult:
    """Write `.voiceqa/bugs/<run-id>-<slug>.md`, redacted; an existing file gets -2, -3."""
    text = redact_text(to_markdown(report))
    folder = _bugs_dir(project)
    stem = f"{report.run_id}-{_slug(redact_text(report.title))}"
    if not dry_run:
        folder.mkdir(parents=True, exist_ok=True)
    n = 1
    while True:
        path = folder / (f"{stem}.md" if n == 1 else f"{stem}-{n}.md")
        n += 1
        if path.is_symlink():
            raise BugError(f"{path} is a symlink; refusing to write through it")
        if dry_run:
            if not path.exists():
                return SinkResult("markdown", done=False, path=path)
            continue
        try:
            # "x" never replaces a file, even one created since the check above.
            with path.open("x", encoding="utf-8") as file:
                file.write(text)
        except FileExistsError:
            continue
        return SinkResult("markdown", done=True, path=path)


def _clean_report(report: Path) -> tuple[str, Path]:
    title = read_title(report)
    text = report.read_text(encoding="utf-8")
    if redact_text(text) != text:
        raise BugError(
            f"{report}: holds secrets voiceqa would redact; write it with voiceqa or remove them"
        )
    return title, report.resolve()


def _post(sink: Sink, argv: list[str], project: Path) -> SinkResult:
    try:
        proc = subprocess.run(
            argv,
            cwd=project,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=POST_TIMEOUT,
            check=False,
        )
    except FileNotFoundError:
        raise BugError(f"{argv[0]}: command not found") from None
    except subprocess.TimeoutExpired:
        raise BugError(f"{argv[0]} did not finish in {POST_TIMEOUT}s; nothing confirmed") from None
    if proc.returncode != 0:
        detail = redact_text(proc.stderr.strip() or proc.stdout.strip())[-500:]
        raise BugError(f"{argv[0]} failed (exit {proc.returncode}): {detail}")
    return SinkResult(sink, done=True, argv=argv, output=redact_text(proc.stdout.strip()))


def github_argv(title: str, report: Path, labels: Sequence[str] = ()) -> list[str]:
    argv = ["gh", "issue", "create", "--title", title, "--body-file", str(report)]
    for label in labels:
        argv += ["--label", label]
    return argv


def file_github(
    report: Path,
    project: Path,
    *,
    labels: Sequence[str] = (),
    dry_run: bool = False,
    confirmed: bool = False,
) -> SinkResult:
    """Open a GitHub issue from a report file with `gh`, in the project folder."""
    title, body = _clean_report(report)
    if shutil.which("gh") is None:
        raise BugError(f"gh (GitHub CLI) is not installed. {GH_INSTALL}")
    argv = github_argv(title, body, labels)
    if dry_run or not confirmed:
        return SinkResult("github", done=False, argv=argv)
    status = subprocess.run(
        ["gh", "auth", "status"],
        cwd=project,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if status.returncode != 0:
        raise BugError("gh is not signed in to GitHub. Run: gh auth login")
    return _post("github", argv, project)


def command_argv(command: str, title: str, report: Path) -> list[str]:
    """Split first, then substitute, so a title can never add arguments or shell syntax."""
    try:
        parts = shlex.split(command)
    except ValueError as exc:
        raise BugError(f"bugs.command cannot be split: {exc}") from None
    if not parts:
        raise BugError("bugs.command is empty")
    values = {"title": title, "report": str(report)}
    return [_PLACEHOLDER.sub(lambda m: values[m.group(1)], part) for part in parts]


def file_command(
    report: Path,
    project: Path,
    command: str,
    *,
    dry_run: bool = False,
    confirmed: bool = False,
) -> SinkResult:
    """Run the profile's `bugs.command` without a shell, in the project folder."""
    title, body = _clean_report(report)
    argv = command_argv(command, title, body)
    if shutil.which(argv[0]) is None:
        raise BugError(f"{argv[0]}: not found; check bugs.command in .voiceqa/profile.toml")
    if dry_run or not confirmed:
        return SinkResult("command", done=False, argv=argv)
    return _post("command", argv, project)


def file_report(
    sink: Literal["github", "command"],
    report: Path,
    project: Path,
    bugs: Bugs,
    *,
    dry_run: bool = False,
    confirmed: bool = False,
) -> SinkResult:
    """File a written report to one outward sink with the profile's settings."""
    if sink == "github":
        return file_github(
            report, project, labels=bugs.labels, dry_run=dry_run, confirmed=confirmed
        )
    if not bugs.command:
        raise BugError('sink "command" needs bugs.command in .voiceqa/profile.toml')
    return file_command(report, project, bugs.command, dry_run=dry_run, confirmed=confirmed)
