"""`voiceqa init`: detect stack, e2e runner, dev URL and database, then write the files."""

import json
import os
import re
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path
from string import Template
from typing import Any, Literal

from voiceqa.profile import E2E, Database, Environment, Profile, Project, dump

MCP_ENTRY: dict[str, Any] = {"command": "voiceqa", "args": ["mcp"]}
JUNIT_PATH = ".voiceqa/runs/e2e-junit.xml"

_SKIP_DIRS = {"node_modules", "venv", "dist", "build", "__pycache__", "site-packages", "target"}
_JS_STACK = {
    "react": "react",
    "react-router": "react-router",
    "react-router-dom": "react-router",
    "express": "express",
    "fastify": "fastify",
    "@nestjs/core": "nest",
    "vite": "vite",
    "next": "next",
}
_PY_STACK = {"django": "django", "fastapi": "fastapi", "flask": "flask"}
_JS_CONFIG_SUFFIXES = (".ts", ".js", ".mjs", ".cjs", ".mts", ".cts")
_TEST_FILE = re.compile(r"\.(spec|test|cy)\.[cm]?[jt]sx?$|^test_\w*\.py$|_test\.py$")
_DB_VAR = re.compile(r"\w*(DATABASE|DB|POSTGRES|PG|MYSQL|SQLITE|SQLALCHEMY)\w*_(URL|URI|DSN)")
_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_]\w*)\s*=\s*(.*)$")
_COMPOSE_LINE = re.compile(r"^\s*-?\s*[\"']?([A-Za-z_]\w*)\s*[:=]\s*(.*)$")
_PORT_FLAG = re.compile(r"(?:--port[= ]|-p\s+|PORT=)(\d{2,5})\b")

_GITIGNORE = "runs/\n"
_CATALOG_README = """# Catalog

What voiceqa has learned about this app: its screens, the field maps from screen to API to
database, the SQL that reproduces each API response, and its rules (proposed until you accept
them). voiceqa adds to it as it explores; commit it so every run starts from what is known.
"""
_KNOWN_ANSWERS_README = """# Known answers

Signed-off cases: the data that goes in, the results that must come out, where the expected
values came from and who signed them off. Only these prove a calculation is correct; voiceqa
never accepts the app's own output as an expected value without sign-off.
"""
_PROFILE_HEADER = "# voiceqa project profile, written by `voiceqa init`. Edit freely.\n\n"


@dataclass(frozen=True)
class FileAction:
    path: str
    action: Literal["create", "update", "unchanged", "skip"]
    reason: str = ""


@dataclass
class InitReport:
    project_dir: Path
    profile: Profile
    dry_run: bool
    detected: dict[str, str] = field(default_factory=dict)
    files: list[FileAction] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)

    @property
    def written(self) -> list[str]:
        """Files created or updated (or, in a dry run, that would be)."""
        return [f.path for f in self.files if f.action in ("create", "update")]

    @property
    def skipped(self) -> list[str]:
        return [f.path for f in self.files if f.action == "skip"]


@dataclass
class _Dir:
    path: Path
    package: dict[str, Any]
    js: set[str]
    py: set[str]


def run(
    project_dir: Path, *, yes: bool = False, dry_run: bool = False, mcp: bool = False
) -> InitReport:
    """Detect the setup and write voiceqa's files; existing files are kept unless `yes`."""
    root = project_dir.resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"{project_dir} is not a directory")
    dirs = [_read_dir(d) for d in [root, *_subdirs(root)]]
    detected: dict[str, str] = {}
    warnings: list[str] = []
    questions = ["Which environment is production, and what is its URL?"]

    stack = _stack(dirs)
    detected["stack"] = ", ".join(stack) or "unknown"
    if not stack:
        questions.append("What is this app built with? No package.json or Python project found.")

    dev_url = _dev_url(dirs)
    detected["dev_url"] = dev_url

    databases = _databases(root, dirs)
    database: dict[str, Database] = {}
    if databases:
        var, source, engine = databases[0]
        database["local"] = Database(url_env=var)
        detected["database"] = f"{var} in {source} ({engine})"
        others = sorted({f"{v} in {s}" for v, s, _ in databases[1:]} - {f"{var} in {source}"})
        if others:
            warnings.append(f"Several database URLs found; using {var} from {source}.")
            questions.append(f"Is {var} the local database? Also found: {', '.join(others)}.")
    else:
        detected["database"] = "none found"
        questions.append("Where is the local database? Name the environment variable with its URL.")

    found_e2e = _e2e(root, dirs)
    e2e = None
    if found_e2e:
        detected["e2e"], e2e = found_e2e
        if e2e.results == "command" and not e2e.pass_pattern:
            questions.append(
                "What does the e2e runner print when tests pass and when one fails? "
                "Set pass_pattern and fail_pattern, or voiceqa reads the exit code only."
            )
    else:
        detected["e2e"] = "none found"
        questions.append("How are the end-to-end tests run, if there are any?")
    questions.append("Should bugs also go to GitHub issues or another tracker?")

    profile = Profile(
        project=Project(name=_project_name(root, dirs[0]), stack=stack),
        environments={
            "dev": Environment(
                url=dev_url, database="local" if database else "none", writes="allow"
            )
        },
        database=database,
        e2e=e2e,
    )
    report = InitReport(root, profile, dry_run, detected, warnings=warnings, questions=questions)

    skill = Template(files("voiceqa").joinpath("templates/project-skill.md").read_text("utf-8"))
    planned = {
        ".voiceqa/profile.toml": _PROFILE_HEADER + dump(profile),
        ".voiceqa/.gitignore": _GITIGNORE,
        ".voiceqa/catalog/README.md": _CATALOG_README,
        ".voiceqa/known-answers/README.md": _KNOWN_ANSWERS_README,
        ".claude/skills/voiceqa/SKILL.md": skill.substitute(project=profile.project.name),
    }
    writes: dict[Path, str] = {}
    for rel, content in planned.items():
        action = _plan_file(root, rel, content, yes)
        report.files.append(action)
        if action.action in ("create", "update"):
            writes[root / rel] = content
    # The plugin already serves the tools; a second entry would start a second server.
    if mcp:
        mcp_action, mcp_content = _plan_mcp(root, yes)
        report.files.append(mcp_action)
        if mcp_content is not None:
            writes[root / ".mcp.json"] = mcp_content
    report.warnings += [f"{f.path}: {f.reason}" for f in report.files if f.action == "skip"]

    if not dry_run:
        for path, content in writes.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    return report


def render(report: InitReport) -> str:
    lines = [
        "Dry run: nothing was written."
        if report.dry_run
        else f"voiceqa init in {report.project_dir}"
    ]
    lines += ["", "Detected:", *(f"  {k}: {v}" for k, v in report.detected.items()), "", "Files:"]
    for f in report.files:
        lines.append(f"  {f.action:<9} {f.path}" + (f"  ({f.reason})" if f.reason else ""))
    if report.warnings:
        lines += ["", "Warnings:", *(f"  {w}" for w in report.warnings)]
    lines += ["", "Ask the user:", *(f"  {q}" for q in report.questions)]
    return "\n".join(lines)


def _subdirs(root: Path) -> list[Path]:
    return sorted(
        d
        for d in root.iterdir()
        if d.is_dir()
        and not d.is_symlink()
        and not d.name.startswith(".")
        and d.name not in _SKIP_DIRS
    )


def _read_dir(path: Path) -> _Dir:
    package: dict[str, Any] = {}
    try:
        loaded = json.loads((path / "package.json").read_text("utf-8"))
        package = loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        pass
    js: set[str] = set()
    for key in ("dependencies", "devDependencies", "peerDependencies"):
        if isinstance(package.get(key), dict):
            js |= set(package[key])
    return _Dir(path, package, js, _python_deps(path))


def _python_deps(path: Path) -> set[str]:
    requirements: list[str] = []
    names: set[str] = set()
    try:
        pyproject = tomllib.loads((path / "pyproject.toml").read_text("utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        pyproject = {}
    project = pyproject.get("project", {})
    requirements += _strings(project.get("dependencies"))
    for group in _dict(project.get("optional-dependencies")).values():
        requirements += _strings(group)
    for group in _dict(pyproject.get("dependency-groups")).values():
        requirements += _strings(group)
    poetry = _dict(_dict(pyproject.get("tool")).get("poetry"))
    names |= set(_dict(poetry.get("dependencies"))) | set(_dict(poetry.get("dev-dependencies")))
    for group in _dict(poetry.get("group")).values():
        names |= set(_dict(_dict(group).get("dependencies")))
    for req_file in sorted(path.glob("requirements*.txt")):
        requirements += req_file.read_text("utf-8", errors="replace").splitlines()
    for requirement in requirements:
        if match := re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", requirement):
            names.add(match[1])
    return {n.lower().replace("_", "-") for n in names}


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _strings(value: Any) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _stack(dirs: list[_Dir]) -> list[str]:
    stack: list[str] = []
    for d in dirs:
        found = [name for dep, name in _JS_STACK.items() if dep in d.js]
        found += [name for dep, name in _PY_STACK.items() if dep in d.py]
        stack += [name for name in found if name not in stack]
    return stack


def _project_name(root: Path, top: _Dir) -> str:
    if isinstance(top.package.get("name"), str) and top.package["name"]:
        return str(top.package["name"])
    try:
        name = (
            tomllib.loads((root / "pyproject.toml").read_text("utf-8"))
            .get("project", {})
            .get("name")
        )
    except (OSError, tomllib.TOMLDecodeError):
        name = None
    return name if isinstance(name, str) and name else root.name


def _dev_url(dirs: list[_Dir]) -> str:
    frontend_first = sorted(dirs, key=lambda d: not ({"vite", "next", "react"} & d.js))
    for d in frontend_first:
        scripts = _dict(d.package.get("scripts"))
        for name in ("dev", "start", "serve"):
            if isinstance(scripts.get(name), str) and (port := _PORT_FLAG.search(scripts[name])):
                return f"http://localhost:{port[1]}"
        for config in sorted(d.path.glob("vite.config.*")):
            if port := re.search(r"\bport\s*:\s*(\d{2,5})\b", config.read_text("utf-8", "replace")):
                return f"http://localhost:{port[1]}"
        if "vite" in d.js:
            return "http://localhost:5173"
        if "next" in d.js:
            return "http://localhost:3000"
    for d in dirs:
        if {"django", "fastapi"} & d.py:
            return "http://localhost:8000"
        if "flask" in d.py:
            return "http://localhost:5000"
    return "http://localhost:3000"


def _databases(root: Path, dirs: list[_Dir]) -> list[tuple[str, str, str]]:
    """(variable, file it is in, engine) for each database URL; the URL itself is never kept."""
    found: list[tuple[str, str, str]] = []
    for d in dirs:
        env_files = [d.path / ".env.local", d.path / ".env"]
        compose_files = sorted(
            [*d.path.glob("docker-compose*.y*ml"), *d.path.glob("compose*.y*ml")]
        )
        for path, line_re in [
            *((p, _ENV_LINE) for p in env_files),
            *((p, _COMPOSE_LINE) for p in compose_files),
        ]:
            for name, value in _assignments(path, line_re):
                engine = _engine(value)
                if engine and _DB_VAR.fullmatch(name.upper()):
                    found.append((name, _rel(root, path), engine))
    return found


def _assignments(path: Path, line_re: re.Pattern[str]) -> Iterator[tuple[str, str]]:
    if not path.is_file():
        return
    for line in path.read_text("utf-8", errors="replace").splitlines():
        if match := line_re.match(line):
            yield match[1], match[2].strip().strip("\"'")


def _engine(url: str) -> str | None:
    scheme = url.split(":", 1)[0].split("+", 1)[0].lower() if ":" in url else ""
    if scheme in ("postgres", "postgresql"):
        return "postgres"
    if scheme in ("mysql", "mariadb"):
        return "mysql"
    if scheme in ("sqlite", "file"):
        return "sqlite"
    return None


def _e2e(root: Path, dirs: list[_Dir]) -> tuple[str, E2E] | None:
    for d in dirs:
        found = _playwright(root, d) or _cypress(root, d) or _pytest(root, d) or _custom(root, d)
        if found:
            return found
    return None


def _cd(root: Path, d: _Dir) -> str:
    return "" if d.path == root else f"cd {_rel(root, d.path)} && "


def _playwright(root: Path, d: _Dir) -> tuple[str, E2E] | None:
    configs = [
        p for p in sorted(d.path.glob("playwright.config.*")) if p.suffix in _JS_CONFIG_SUFFIXES
    ]
    if not configs:
        return None
    text = configs[0].read_text("utf-8", errors="replace")
    test_dir = re.search(r"testDir\s*:\s*['\"]([^'\"]+)['\"]", text)
    tests = (
        d.path / test_dir[1]
        if test_dir
        else _first_dir(d.path, "e2e", "tests/e2e", "tests") or d.path
    )
    junit = re.search(r"['\"]junit['\"]\s*,\s*\{[^}]*outputFile\s*:\s*['\"]([^'\"]+)['\"]", text)
    if junit:
        command, junit_path = "npx playwright test", _rel(root, d.path / junit[1])
    else:
        # Leaves the project's own reporter config alone; adds junit for this run only.
        output = os.path.relpath(root / JUNIT_PATH, d.path)
        command = f"PLAYWRIGHT_JUNIT_OUTPUT_NAME={output} npx playwright test --reporter=list,junit"
        junit_path = JUNIT_PATH
    e2e = E2E(
        command=_cd(root, d) + command,
        tests_dir=_rel(root, tests),
        results="junit",
        junit_path=junit_path,
        example_test=_example_test(root, tests),
    )
    return "playwright", e2e


def _cypress(root: Path, d: _Dir) -> tuple[str, E2E] | None:
    if not any((d.path / f"cypress.config{s}").is_file() for s in _JS_CONFIG_SUFFIXES):
        return None
    tests = d.path / "cypress" / "e2e"
    e2e = E2E(
        command=_cd(root, d) + "npx cypress run",
        tests_dir=_rel(root, tests) if tests.is_dir() else None,
        results="command",
        pass_pattern=r"All specs passed!",
        fail_pattern=r"\d+ of \d+ failed",
        example_test=_example_test(root, tests),
    )
    return "cypress", e2e


def _pytest(root: Path, d: _Dir) -> tuple[str, E2E] | None:
    if "pytest-playwright" not in d.py:
        return None
    tests = _first_dir(d.path, "e2e", "tests/e2e", "tests")
    target = f" {_rel(d.path, tests)}" if tests else ""
    output = os.path.relpath(root / JUNIT_PATH, d.path)
    e2e = E2E(
        command=f"{_cd(root, d)}{_python(d.path)} -m pytest{target} --junitxml={output}",
        tests_dir=_rel(root, tests) if tests else None,
        results="junit",
        junit_path=JUNIT_PATH,
        example_test=_example_test(root, tests) if tests else None,
    )
    return "pytest-playwright", e2e


def _custom(root: Path, d: _Dir) -> tuple[str, E2E] | None:
    runners = {
        ".sh": "bash",
        ".py": _python(d.path),
        ".js": "node",
        ".mjs": "node",
        ".ts": "npx tsx",
    }
    for folder in (d.path / "e2e", d.path / "tests" / "e2e"):
        if not folder.is_dir():
            continue
        for script in sorted(folder.iterdir()):
            if not (script.is_file() and script.name.startswith("run")):
                continue
            path = _rel(d.path, script)
            if script.suffix in runners:
                command = f"{runners[script.suffix]} {path}"
            elif not script.suffix and os.access(script, os.X_OK):
                command = f"./{path}"
            else:
                continue
            e2e = E2E(
                command=_cd(root, d) + command,
                tests_dir=_rel(root, folder),
                results="command",
                example_test=_example_test(root, folder),
            )
            return "custom runner", e2e
    return None


def _python(path: Path) -> str:
    if (path / "uv.lock").is_file():
        return "uv run python"
    if (path / "poetry.lock").is_file():
        return "poetry run python"
    return "python"


def _first_dir(base: Path, *names: str) -> Path | None:
    return next((base / n for n in names if (base / n).is_dir()), None)


def _example_test(root: Path, tests: Path) -> str | None:
    if not tests.is_dir():
        return None
    for path in sorted(tests.rglob("*")):
        if (
            _TEST_FILE.search(path.name)
            and path.is_file()
            and not _SKIP_DIRS & set(path.relative_to(tests).parts)
        ):
            return _rel(root, path)
    return None


def _rel(base: Path, path: Path) -> str:
    return Path(os.path.relpath(path, base)).as_posix()


def _through_symlink(root: Path, path: Path) -> bool:
    while path != root:
        if path.is_symlink():
            return True
        path = path.parent
    return False


def _plan_file(root: Path, rel: str, content: str, yes: bool) -> FileAction:
    path = root / rel
    if _through_symlink(root, path):
        return FileAction(rel, "skip", "path goes through a symlink; not followed")
    if not path.exists():
        return FileAction(rel, "create")
    if not path.is_file():
        return FileAction(rel, "skip", "exists and is not a file")
    if path.read_text("utf-8", errors="replace") == content:
        return FileAction(rel, "unchanged")
    if yes:
        return FileAction(rel, "update")
    return FileAction(rel, "skip", "exists; rerun with --yes to replace it")


def _plan_mcp(root: Path, yes: bool) -> tuple[FileAction, str | None]:
    rel = ".mcp.json"
    path = root / rel
    if _through_symlink(root, path):
        return FileAction(rel, "skip", "path goes through a symlink; not followed"), None
    if not path.exists():
        return FileAction(rel, "create"), json.dumps(
            {"mcpServers": {"voiceqa": MCP_ENTRY}}, indent=2
        ) + "\n"
    text = path.read_text("utf-8", errors="replace")
    try:
        config = json.loads(text)
    except ValueError:
        return FileAction(rel, "skip", "not valid JSON; add the voiceqa server by hand"), None
    servers = config.setdefault("mcpServers", {}) if isinstance(config, dict) else None
    if not isinstance(servers, dict):
        return FileAction(
            rel, "skip", "mcpServers is not an object; add the voiceqa server by hand"
        ), None
    current = servers.get("voiceqa")
    if current == MCP_ENTRY:
        return FileAction(rel, "unchanged"), None
    if current is not None and not yes:
        return FileAction(
            rel, "skip", "has a different voiceqa server; rerun with --yes to replace it"
        ), None
    servers["voiceqa"] = MCP_ENTRY
    indent_match = re.search(r"\n([ \t]+)\S", text)
    indent: str | int = 2
    if indent_match:
        indent = "\t" if "\t" in indent_match[1] else len(indent_match[1])
    return FileAction(rel, "update"), json.dumps(config, indent=indent, ensure_ascii=False) + "\n"
