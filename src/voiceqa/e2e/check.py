"""Doctor check: the profile's e2e command can start."""

import os
import re
import shlex
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from voiceqa.e2e.results import scrub
from voiceqa.e2e.runner import PROFILE_FILE
from voiceqa.profile import ProfileError, load

if TYPE_CHECKING:
    from voiceqa.doctor import Check

_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_]\w*=")
_SCRIPT = re.compile(r"\.(?:py|sh|js|mjs|cjs|ts|mts)$")


def check_e2e(project_dir: Path, which: Callable[[str], str | None] = shutil.which) -> "Check":
    # Imported here so doctor can import this module at its top without a cycle.
    from voiceqa.doctor import Check

    name = "E2E command"
    path = project_dir / PROFILE_FILE
    if not path.exists():
        return Check(name, "ok", f"no project profile in {project_dir}")
    try:
        profile = load(path)
    except ProfileError as exc:
        return Check(name, "warn", exc.problems[0], f"Fix {path}.")
    if profile.e2e is None:
        return Check(name, "ok", "no [e2e] section in the profile")
    command = profile.e2e.command
    problem = missing_program(project_dir, command, which)
    if problem:
        return Check(name, "fail", problem, f"Install it, or fix [e2e] command in {path}.")
    return Check(name, "ok", scrub(command))


def missing_program(
    project_dir: Path, command: str, which: Callable[[str], str | None] = shutil.which
) -> str | None:
    """Why the command's program cannot start, or None; the command is read, never run."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError as exc:
        return f"cannot read the command: {exc}"
    cwd = project_dir.resolve()
    while len(tokens) >= 3 and tokens[0] == "cd" and tokens[2] == "&&":
        cwd, tokens = (cwd / tokens[1]).resolve(), tokens[3:]
    if not cwd.is_dir():
        return f"folder {cwd} does not exist"
    while tokens and _ENV_ASSIGNMENT.match(tokens[0]):
        tokens = tokens[1:]
    if not tokens:
        return "the command is empty"
    program, args = tokens[0], [a for a in tokens[1:] if not a.startswith("-")]
    if "/" in program:
        target = cwd / program
        if target.is_file() and os.access(target, os.X_OK):
            return None
        return f"{program} is not an executable file in {cwd}"
    if which(program) is None:
        return f"{program} is not on PATH"
    if program == "npx" and args:
        tool = args[0]
        bins = (d / "node_modules" / ".bin" / tool for d in (cwd, *cwd.parents))
        if not any(b.exists() for b in bins):
            return f"{tool} is not installed (no node_modules/.bin/{tool}); run npm install"
    script = next((a for a in args if _SCRIPT.search(a)), None)
    if script and not (cwd / script).is_file():
        return f"{script} does not exist in {cwd}"
    return None
