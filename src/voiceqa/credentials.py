"""Credentials an e2e run needs: from the environment, the macOS Keychain or the project's file.

Values live in memory only. They are never logged, returned by a tool, copied or written; a
`.py` credentials file is never executed or imported, only put on the run's PYTHONPATH.
"""

import json
import os
import shlex
import subprocess
import sys
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from voiceqa.profile import Credentials, file_kind, load

PROFILE_FILE = Path(".voiceqa") / "profile.toml"
SECURITY = "/usr/bin/security"
_TIMEOUT = 30.0
_MAIN_CHECKOUT = ("rev-parse", "--path-format=absolute", "--git-common-dir", "--show-prefix")

# (argv, stdin) -> (exit code, stdout). Tests pass a fake so the real Keychain is never touched.
Runner = Callable[[list[str], str | None], tuple[int, str]]
Keychain = Callable[[str, str], str | None]


class CredentialsError(Exception):
    """A credentials file or Keychain entry that cannot be used; the message never holds a value."""


def service(project_name: str) -> str:
    return f"voiceqa:{project_name}"


@dataclass(frozen=True)
class Resolved:
    project: str
    sources: dict[str, str]
    missing: list[str]
    values: dict[str, str] = field(repr=False)
    pythonpath: list[str]
    file: str | None = None

    def public(self) -> dict[str, Any]:
        """What a tool result or the CLI may show: names, sources and missing names, no values."""
        shown: dict[str, Any] = {
            "names": list(self.sources),
            "sources": dict(self.sources),
            "missing": list(self.missing),
        }
        if self.file is not None:
            shown["file"] = self.file
        return shown

    def render(self) -> str:
        lines = [f"Credentials ({len(self.sources) - len(self.missing)} of {len(self.sources)}):"]
        lines += [f"  {name}: {source}" for name, source in self.sources.items()]
        if self.file is not None:
            lines.append(f"  file: {self.file}")
        return "\n".join(lines)

    def fix(self) -> str:
        names, svc = ", ".join(self.missing), shlex.quote(service(self.project))
        return (
            f"Ask the user to set {names} in the environment, or to save each one to the macOS "
            f"Keychain themselves: security add-generic-password -U -s {svc} -a <NAME> -w"
            " (it prompts for the value). Claude must never ask for the value in chat."
        )


def _run(argv: list[str], stdin: str | None) -> tuple[int, str]:
    try:
        done = subprocess.run(
            argv, input=stdin, capture_output=True, text=True, timeout=_TIMEOUT, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return done.returncode, done.stdout


def keychain_get(service: str, account: str, run: Runner = _run) -> str | None:
    """A generic password from the login Keychain, or None if there is none or this is not macOS."""
    if sys.platform != "darwin":
        return None
    code, out = run([SECURITY, "find-generic-password", "-s", service, "-a", account, "-w"], None)
    if code != 0:
        return None
    return out.removesuffix("\n") or None


def _quote(text: str) -> str:
    # security's interactive parser: inside double quotes a backslash takes the next character
    # literally. It splits on newlines and drops an empty "" argument, so those cannot be sent.
    if not text or any((ord(c) < 32 and c != "\t") or c == "\x7f" for c in text):
        raise CredentialsError("an empty text or one with a control character cannot be saved")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def keychain_set(service: str, account: str, value: str, run: Runner = _run) -> None:
    """Save a generic password; the value goes to security's stdin, never its argv (seen by ps)."""
    if sys.platform != "darwin":
        raise CredentialsError("the Keychain is only available on macOS")
    args = ["-U", "-s", _quote(service), "-a", _quote(account), "-w", _quote(value)]
    line = " ".join(["add-generic-password", *args])
    code, _ = run([SECURITY, "-i"], line + "\n")
    if code != 0:
        raise CredentialsError(f"security could not save {account} for {service} (exit {code})")


def main_checkout(project_root: Path) -> Path | None:
    """The same project folder in the repository's main checkout, when this is another worktree."""
    try:
        done = subprocess.run(
            ["git", "-C", str(project_root), *_MAIN_CHECKOUT],
            capture_output=True,
            text=True,
            timeout=_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    lines = done.stdout.split("\n")
    if done.returncode != 0 or len(lines) < 2:
        return None
    common = Path(lines[0])
    # A bare repository or a submodule has no main working tree beside its git folder.
    if common.name != ".git":
        return None
    main = common.parent / lines[1]
    return None if main.resolve() == project_root.resolve() else main


def find_file(rel: str, project_root: Path) -> Path | None:
    """The credentials file in this checkout, else in the main checkout; read in place."""
    here = project_root / rel
    if here.is_file():
        return here
    main = main_checkout(project_root)
    if main is not None and (main / rel).is_file():
        return main / rel
    return None


def _env_keys(text: str) -> dict[str, str]:
    keys: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.removeprefix("export ").partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].rstrip()
        keys[name.strip()] = value
    return keys


def read_keys(path: Path) -> dict[str, str]:
    """Top-level string keys of a .env, TOML or JSON file. Never called for a .py file."""
    kind = file_kind(path.name)
    if kind not in ("env", "toml", "json"):
        raise CredentialsError(f"{path}: voiceqa reads only .env, .toml and .json files")
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise CredentialsError(f"{path} is not UTF-8 text") from None
    except OSError as exc:
        raise CredentialsError(f"{path}: cannot read: {exc.strerror}") from None
    if kind == "env":
        return _env_keys(text)
    data: Any
    if kind == "toml":
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            raise CredentialsError(f"{path}: not valid TOML: {exc}") from None
    else:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            where = f"line {exc.lineno} column {exc.colno}"
            raise CredentialsError(f"{path}: not valid JSON at {where}") from None
    if not isinstance(data, dict):
        raise CredentialsError(f"{path}: the top level must be a table of names")
    return {
        k: str(v)
        for k, v in data.items()
        if isinstance(v, str | int | float) and not isinstance(v, bool)
    }


def resolve(
    creds: Credentials,
    project_root: Path,
    project_name: str,
    environ: Mapping[str, str] = os.environ,
    keychain: Keychain | None = None,
) -> Resolved:
    """Each name from the environment, then the Keychain, then the project's credentials file."""
    # Looked up at call time so tests can swap keychain_get on this module.
    keychain = keychain or keychain_get
    values: dict[str, str] = {}
    sources: dict[str, str] = {}
    for name in creds.env:
        if environ.get(name):
            values[name], sources[name] = environ[name], "env"
            continue
        secret = keychain(service(project_name), name)
        if secret:
            values[name], sources[name] = secret, "keychain"

    pythonpath: list[str] = []
    shown_file: str | None = None
    if creds.file:
        path = find_file(creds.file, project_root)
        shown_file = str(path) if path else f"{creds.file} (not found)"
        unresolved = [name for name in creds.env if name not in sources]
        if path is not None and file_kind(creds.file) == "py":
            # Never imported here: the e2e run imports it itself, with its folder on PYTHONPATH.
            pythonpath.append(str(path.parent))
            for name in unresolved:
                sources[name] = f"provided by {path} (not read)"
        elif path is not None and unresolved:
            keys = read_keys(path)
            for name in unresolved:
                if keys.get(name):
                    values[name], sources[name] = keys[name], f"file:{path}"

    missing = [name for name in creds.env if name not in sources]
    for name in missing:
        sources[name] = "missing"
    return Resolved(project_name, sources, missing, values, pythonpath, shown_file)


def for_project(project_dir: Path, keychain: Keychain | None = None) -> Resolved | None:
    """The profile's credentials resolved, or None when it has no profile or no [credentials]."""
    path = project_dir / PROFILE_FILE
    if not path.is_file():
        return None
    profile = load(path)
    if profile.credentials is None:
        return None
    return resolve(
        profile.credentials, project_dir.resolve(), profile.project.name, keychain=keychain
    )
