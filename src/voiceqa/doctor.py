"""Environment checks for `voiceqa doctor`, each with a plain-language fix."""

import importlib.util
import os
import shutil
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from voiceqa import chrome, credentials, db, store
from voiceqa.e2e import check_e2e
from voiceqa.profile import ProfileError

Status = Literal["ok", "warn", "fail"]

PROFILE_FILE = Path(".voiceqa") / "profile.toml"
ICLOUD_DESKTOP = Path("Library") / "Mobile Documents" / "com~apple~CloudDocs" / "Desktop"

# Module to import, extra that provides it, what it is for.
DRIVERS = (
    ("sqlalchemy", "sql", "database access"),
    ("psycopg", "postgres", "Postgres"),
    ("pymysql", "mysql", "MySQL"),
)


@dataclass(frozen=True)
class Check:
    name: str
    status: Status
    detail: str
    fix: str = ""


def _installed(module: str) -> bool:
    return importlib.util.find_spec(module) is not None


def check_python(version: tuple[int, ...] = tuple(sys.version_info[:3])) -> Check:
    shown = ".".join(map(str, version))
    if version >= (3, 11):
        return Check("Python", "ok", shown)
    return Check("Python", "fail", f"{shown} is too old", "Install Python 3.11 or newer.")


def check_uv(which: Callable[[str], str | None] = shutil.which) -> Check:
    path = which("uv")
    if path:
        return Check("uv", "ok", path)
    return Check("uv", "warn", "not found on PATH", "Install uv: https://docs.astral.sh/uv/")


def check_playwright(installed: Callable[[str], bool] = _installed) -> Check:
    if installed("playwright"):
        return Check("Playwright", "ok", "installed")
    return Check(
        "Playwright",
        "fail",
        "not installed",
        "Install the browser extra: pip install 'voiceqa[browser]'",
    )


def check_chrome(find: Callable[[], Path] = chrome.executable) -> Check:
    try:
        path = find()
    except chrome.ChromeError as e:
        return Check("Chrome for Testing", "fail", str(e), "Run: playwright install chromium")
    return Check("Chrome for Testing", "ok", str(path))


def check_test_browser(
    profile: Path = chrome.PROFILE_DIR,
    find_running: Callable[[Path], chrome.Endpoint | None] = chrome.find_running,
) -> Check:
    # Information only: the browser is started on demand, so its absence is not a problem.
    endpoint = find_running(profile)
    if endpoint is None:
        return Check("Test browser", "ok", f"not running on {profile}")
    return Check("Test browser", "ok", f"{endpoint.browser} at {endpoint.http_url}")


def check_drivers(installed: Callable[[str], bool] = _installed) -> list[Check]:
    checks = []
    for module, extra, purpose in DRIVERS:
        name = f"Driver {module}"
        if installed(module):
            checks.append(Check(name, "ok", f"installed ({purpose})"))
        else:
            fix = f"Only if you need {purpose}: pip install 'voiceqa[{extra}]'"
            checks.append(Check(name, "warn", "not installed", fix))
    return checks


def check_profile(cwd: Path) -> Check:
    path = cwd / PROFILE_FILE
    if not path.exists():
        return Check("Project profile", "ok", f"none in {cwd}")
    try:
        tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        return Check("Project profile", "fail", f"{path}: {e}", f"Fix the TOML syntax in {path}.")
    return Check("Project profile", "ok", f"{path} parses")


def check_credentials(cwd: Path, keychain: credentials.Keychain | None = None) -> Check:
    # Names and sources only: a value never reaches a check's detail.
    name = "Credentials"
    try:
        found = credentials.for_project(cwd, keychain)
    except ProfileError as e:
        return Check(name, "warn", e.problems[0], f"Fix {cwd / PROFILE_FILE}.")
    except credentials.CredentialsError as e:
        return Check(name, "warn", str(e), "Fix the credentials file named in [credentials].")
    if found is None or not found.sources:
        return Check(name, "ok", "none needed")
    total = len(found.sources)
    if found.missing:
        detail = f"{total - len(found.missing)} of {total} found; missing: "
        return Check(name, "warn", detail + ", ".join(found.missing), found.fix())
    shown = ", ".join(f"{key}: {source}" for key, source in found.sources.items())
    return Check(name, "ok", f"{total} of {total} found ({shown})")


def check_runs_folder(cwd: Path, home: Path | None = None) -> Check:
    name = "Runs folder"
    synced = (home or Path.home()) / ICLOUD_DESKTOP
    if not os.environ.get(store.RUNS_ENV, "").strip() and synced.is_dir():
        return Check(
            name,
            "warn",
            "Desktop syncs to iCloud, so run evidence will upload there.",
            "Turn off Desktop & Documents in iCloud if you do not want that.",
        )
    return Check(name, "ok", str(store.runs_root() / store.project_name(cwd)))


def check_old_runs(cwd: Path) -> Check:
    # Reported only: runs an older voiceqa kept in the project are never moved or deleted.
    old = store.legacy_runs(cwd)
    if not old:
        return Check("Old runs", "ok", "none in the project")
    return Check(
        "Old runs",
        "warn",
        f"{len(old)} runs from an older voiceqa in {cwd / store.LEGACY_RUNS_DIR}",
        f"New runs go to {store.runs_root()}; move or delete the old ones yourself if unneeded.",
    )


def run_checks(cwd: Path | None = None, browser_profile: Path = chrome.PROFILE_DIR) -> list[Check]:
    return [
        check_python(),
        check_uv(),
        check_playwright(),
        # Looked up at call time so tests can swap them on the chrome module.
        check_chrome(chrome.executable),
        check_test_browser(browser_profile, chrome.find_running),
        *check_drivers(),
        check_profile(cwd or Path.cwd()),
        *db.check_database(cwd or Path.cwd()),
        check_e2e(cwd or Path.cwd()),
        check_credentials(cwd or Path.cwd()),
        check_runs_folder(cwd or Path.cwd()),
        check_old_runs(cwd or Path.cwd()),
    ]


def format_table(checks: list[Check]) -> str:
    width = max(len(c.name) for c in checks)
    lines = []
    for c in checks:
        lines.append(f"{c.status.upper():<4}  {c.name:<{width}}  {c.detail}")
        if c.fix:
            lines.append(f"{'':<4}  {'':<{width}}  fix: {c.fix}")
    return "\n".join(lines)
