import json
from pathlib import Path
from typing import Any

import pytest

from voiceqa import init
from voiceqa.profile import load

ALLOWED = {
    ".voiceqa/profile.toml",
    ".voiceqa/.gitignore",
    ".voiceqa/catalog/README.md",
    ".voiceqa/known-answers/README.md",
    ".claude/skills/voiceqa/SKILL.md",
}
SECRET = "s3cretpw"


def _make(root: Path, project: dict[str, str]) -> None:
    for rel, content in project.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def _snapshot(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _run(root: Path, **kwargs: bool) -> init.InitReport:
    """Run init and check it changed nothing outside the files it owns."""
    before = _snapshot(root)
    report = init.run(root, **kwargs)
    after = _snapshot(root)
    allowed = ALLOWED | ({".mcp.json"} if kwargs.get("mcp") else set())
    assert set(after) - set(before) <= allowed
    assert {k: v for k, v in after.items() if k not in allowed} == {
        k: v for k, v in before.items() if k not in allowed
    }
    return report


def _actions(report: init.InitReport) -> dict[str, str]:
    return {f.path: f.action for f in report.files}


REACT_EXPRESS = {
    "package.json": json.dumps(
        {"name": "shop", "private": True, "devDependencies": {"@playwright/test": "^1.45"}}
    ),
    "playwright.config.ts": "export default defineConfig({ testDir: './e2e' });\n",
    "e2e/helpers.ts": "export {};\n",
    "e2e/cart.spec.ts": "test('cart', async () => {});\n",
    "web/package.json": json.dumps(
        {
            "scripts": {"dev": "vite --port 5174"},
            "dependencies": {"react": "^19", "react-router-dom": "^7"},
            "devDependencies": {"vite": "^6"},
        }
    ),
    "server/package.json": json.dumps({"dependencies": {"express": "^5"}}),
    "server/.env": f"PORT=4000\nexport DATABASE_URL='postgres://app:{SECRET}@localhost:5432/shop'\n",
    "node_modules/react/package.json": json.dumps({"dependencies": {"next": "1"}}),
}


def test_react_vite_express_playwright(tmp_path: Path) -> None:
    _make(tmp_path, REACT_EXPRESS)
    report = _run(tmp_path)

    profile = report.profile
    assert profile.project.name == "shop"
    assert profile.project.stack == ["express", "react", "react-router", "vite"]
    assert profile.environments["dev"].url == "http://localhost:5174"
    assert report.sources["dev_url"] == "web/package.json scripts.dev"
    # A database variable is only asked about, never written on its own.
    assert profile.environments["dev"].database == "none"
    assert profile.database == {}
    assert report.detected["database"] == "DATABASE_URL (postgres)"
    assert report.sources["database"] == "server/.env:2"
    assert any(
        "LOCAL database" in q and "DATABASE_URL from server/.env:2" in q for q in report.questions
    )
    assert report.sources["e2e"] == "playwright.config.ts"
    assert profile.e2e is not None
    assert profile.e2e.results == "junit"
    assert profile.e2e.command == (
        "PLAYWRIGHT_JUNIT_OUTPUT_NAME=.voiceqa/runs/e2e-junit.xml "
        "npx playwright test --reporter=list,junit"
    )
    assert profile.e2e.tests_dir == "e2e"
    assert profile.e2e.example_test == "e2e/cart.spec.ts"
    assert set(_actions(report).values()) == {"create"}
    assert set(report.written) == ALLOWED

    assert load(tmp_path / ".voiceqa/profile.toml") == profile
    assert (tmp_path / ".voiceqa/.gitignore").read_text() == "runs/\n"
    assert not (tmp_path / ".mcp.json").exists()
    skill = (tmp_path / ".claude/skills/voiceqa/SKILL.md").read_text()
    assert skill.startswith("---\nname: voiceqa\ndescription: ")
    assert "# voiceqa in shop" in skill

    written = "".join(p.read_text() for p in (tmp_path / ".voiceqa").rglob("*") if p.is_file())
    assert SECRET not in written
    assert SECRET not in init.render(report)
    assert SECRET not in repr(report)


def test_fastapi_pytest_playwright_sqlite(tmp_path: Path) -> None:
    _make(
        tmp_path,
        {
            "pyproject.toml": (
                '[project]\nname = "api"\ndependencies = ["fastapi>=0.110", "uvicorn"]\n'
                '[dependency-groups]\ndev = ["pytest", "pytest_playwright>=0.5"]\n'
            ),
            "uv.lock": "",
            "tests/e2e/conftest.py": "",
            "tests/e2e/test_login.py": "def test_login(): ...\n",
            ".env.local": "DATABASE_URL=sqlite:///./app.db\n",
        },
    )
    report = _run(tmp_path)

    profile = report.profile
    assert profile.project.name == "api"
    assert profile.project.stack == ["fastapi"]
    assert profile.environments["dev"].url == "http://localhost:8000"
    assert (
        report.sources["dev_url"]
        == "fastapi's default port; fastapi is a dependency of the project"
    )
    assert report.detected["database"] == "DATABASE_URL (sqlite)"
    assert profile.database == {}
    assert any(
        "DATABASE_URL from .env.local:1 (sqlite file: sqlite:///./app.db)" in q
        for q in report.questions
    )
    assert report.detected["e2e"] == "pytest-playwright"
    assert report.sources["e2e"] == "pyproject.toml:5"
    assert profile.e2e is not None
    assert profile.e2e.command == (
        "uv run python -m pytest tests/e2e --junitxml=.voiceqa/runs/e2e-junit.xml"
    )
    assert profile.e2e.junit_path == ".voiceqa/runs/e2e-junit.xml"
    assert profile.e2e.example_test == "tests/e2e/test_login.py"


def test_custom_python_runner_and_compose_databases(tmp_path: Path) -> None:
    _make(
        tmp_path,
        {
            "requirements.txt": "# app\nFlask==3.0\nrequests\n",
            "e2e/run_e2e.py": "print('ok')\n",
            "e2e/cases/checkout_test.py": "",
            "docker-compose.yml": (
                "services:\n  api:\n    environment:\n"
                "      - DATABASE_URL=mysql://root@db/app\n"
                "      SENTRY_URL: https://sentry.example.com\n"
                "      REPORTING_DB_URL: postgres://reader@reports/app\n"
                "      CACHE_DB_URL: ${CACHE_DB_URL}\n"
            ),
        },
    )
    report = _run(tmp_path)

    profile = report.profile
    assert profile.project.name == tmp_path.name
    assert profile.project.stack == ["flask"]
    assert profile.environments["dev"].url == "http://localhost:5000"
    assert profile.database == {}
    assert report.detected["e2e"] == "custom runner"
    assert report.sources["e2e"] == "e2e/run_e2e.py"
    assert profile.e2e is not None
    assert profile.e2e.command == "python e2e/run_e2e.py"
    assert profile.e2e.results == "command"
    assert profile.e2e.example_test == "e2e/cases/checkout_test.py"
    question = next(q for q in report.questions if "LOCAL database" in q)
    assert "DATABASE_URL from docker-compose.yml:4" in question
    assert "REPORTING_DB_URL from docker-compose.yml:6" in question
    assert "CACHE_DB_URL" not in question
    assert any("pass_pattern" in q for q in report.questions)


def test_cypress_in_a_subfolder_with_next(tmp_path: Path) -> None:
    _make(
        tmp_path,
        {
            "frontend/package.json": json.dumps(
                {"scripts": {"dev": "next dev -p 4100"}, "dependencies": {"next": "15"}}
            ),
            "frontend/cypress.config.js": "module.exports = {};\n",
            "frontend/cypress/e2e/home.cy.ts": "",
        },
    )
    report = _run(tmp_path)

    assert report.profile.project.stack == ["next"]
    assert report.profile.environments["dev"].url == "http://localhost:4100"
    assert report.profile.environments["dev"].database == "none"
    assert report.sources["e2e"] == "frontend/cypress.config.js"
    e2e = report.profile.e2e
    assert e2e is not None
    assert e2e.command == "cd frontend && npx cypress run"
    assert e2e.tests_dir == "frontend/cypress/e2e"
    assert e2e.example_test == "frontend/cypress/e2e/home.cy.ts"
    assert e2e.pass_pattern
    assert any("local database" in q for q in report.questions)


def test_playwright_in_a_subfolder_with_its_own_junit(tmp_path: Path) -> None:
    _make(
        tmp_path,
        {
            "app/package.json": json.dumps({"devDependencies": {"vite": "6"}}),
            "app/vite.config.ts": "export default { server: { port: 5200 } };\n",
            "app/playwright.config.mjs": (
                "export default { reporter: [['junit', { outputFile: 'out/junit.xml' }]] };\n"
            ),
            "app/tests/smoke.test.ts": "",
        },
    )
    report = _run(tmp_path)

    e2e = report.profile.e2e
    assert e2e is not None
    assert e2e.command == "cd app && npx playwright test"
    assert e2e.junit_path == "app/out/junit.xml"
    assert e2e.example_test == "app/tests/smoke.test.ts"
    assert report.profile.environments["dev"].url == "http://localhost:5200"
    assert report.sources == {"dev_url": "app/vite.config.ts:1", "e2e": "app/playwright.config.mjs"}
    text = init.render(report)
    assert "dev_url: http://localhost:5200  (from app/vite.config.ts:1)" in text
    assert "e2e: playwright  (from app/playwright.config.mjs)" in text


def test_two_frontends_are_asked_not_picked(tmp_path: Path) -> None:
    vite = json.dumps({"devDependencies": {"vite": "6"}})
    _make(
        tmp_path,
        {
            "react/package.json": vite,
            "react/vite.config.ts": "export default {\n  server: { port: 5173 },\n};\n",
            "admin/package.json": vite,
            "admin/vite.config.ts": "\n\nexport default { server: { port: 5174 } };\n",
        },
    )
    report = _run(tmp_path)

    listing = (
        "http://localhost:5174 (admin/vite.config.ts:3), "
        "http://localhost:5173 (react/vite.config.ts:2)"
    )
    assert report.detected["dev_url"] == f"candidates {listing}"
    assert "dev_url" not in report.sources
    question = next(q for q in report.questions if "app to test" in q)
    assert listing in question
    assert "http://localhost:5174 is in the profile only as a placeholder" in question
    assert report.profile.environments["dev"].url == "http://localhost:5174"
    assert f"dev_url: candidates {listing}" in init.render(report)


def test_same_database_variable_is_grouped(tmp_path: Path) -> None:
    _make(
        tmp_path,
        {
            "docker-compose.yml": (
                "services:\n  api:\n    environment:\n"
                "      DATABASE_URL: postgres://app@db/app\n"
                "      PROVISION_DATABASE_URL: postgres://admin@db/postgres\n"
            ),
            "node/.env": (
                "DATABASE_URL=postgres://app@localhost/app\n"
                "PROVISION_DATABASE_URL=postgres://admin@localhost/postgres\n"
            ),
            "node/.env.local": "PROVISION_DATABASE_URL=postgres://admin@127.0.0.1/postgres\n",
        },
    )
    report = _run(tmp_path)

    assert report.profile.database == {}
    assert report.detected["database"] == (
        "DATABASE_URL (postgres; docker-compose.yml:4, node/.env:1), "
        "PROVISION_DATABASE_URL (postgres; docker-compose.yml:5, node/.env.local:1, node/.env:2)"
    )
    question = next(q for q in report.questions if "LOCAL database" in q)
    assert question.count("DATABASE_URL from") == 2
    assert "; PROVISION_DATABASE_URL from docker-compose.yml:5, node/.env.local:1, node/.env:2" in (
        question
    )


@pytest.mark.parametrize(
    ("script", "command"),
    [("run.sh", "bash tests/e2e/run.sh"), ("run-all", "./tests/e2e/run-all")],
)
def test_shell_runners(tmp_path: Path, script: str, command: str) -> None:
    _make(tmp_path, {f"tests/e2e/{script}": "#!/bin/sh\n", "tests/e2e/README.md": ""})
    (tmp_path / "tests/e2e" / script).chmod(0o755)
    report = _run(tmp_path)
    assert report.profile.e2e is not None
    assert report.profile.e2e.command == command
    assert report.profile.e2e.example_test is None


def test_empty_project_falls_back(tmp_path: Path) -> None:
    report = _run(tmp_path)
    assert report.profile.environments["dev"].url == "http://localhost:3000"
    assert report.profile.e2e is None
    assert report.detected["stack"] == "unknown"
    assert any("built with" in q for q in report.questions)
    assert any("production" in q for q in report.questions)


def test_mcp_json_merge_keeps_other_servers(tmp_path: Path) -> None:
    original: dict[str, Any] = {
        "mcpServers": {
            "db": {"command": "db-mcp", "args": ["--ro"], "env": {"A": "1"}},
            "docs": {"type": "http", "url": "http://localhost:9000/mcp"},
        },
        "other": [1, 2],
    }
    (tmp_path / ".mcp.json").write_text(json.dumps(original, indent=4) + "\n")
    report = _run(tmp_path, mcp=True)

    assert _actions(report)[".mcp.json"] == "update"
    text = (tmp_path / ".mcp.json").read_text()
    merged = json.loads(text)
    assert merged["other"] == [1, 2]
    assert merged["mcpServers"]["db"] == original["mcpServers"]["db"]
    assert merged["mcpServers"]["docs"] == original["mcpServers"]["docs"]
    assert merged["mcpServers"]["voiceqa"] == {"command": "voiceqa", "args": ["mcp"]}
    assert list(merged["mcpServers"]) == ["db", "docs", "voiceqa"]
    assert '\n    "mcpServers"' in text


def test_mcp_json_without_servers_key(tmp_path: Path) -> None:
    (tmp_path / ".mcp.json").write_text("{}")
    _run(tmp_path, mcp=True)
    assert json.loads((tmp_path / ".mcp.json").read_text()) == {
        "mcpServers": {"voiceqa": init.MCP_ENTRY}
    }


def test_existing_voiceqa_server_needs_yes(tmp_path: Path) -> None:
    custom = {"mcpServers": {"voiceqa": {"command": "uvx", "args": ["voiceqa", "mcp"]}}}
    (tmp_path / ".mcp.json").write_text(json.dumps(custom))

    report = _run(tmp_path, mcp=True)
    assert _actions(report)[".mcp.json"] == "skip"
    assert json.loads((tmp_path / ".mcp.json").read_text()) == custom
    assert any(".mcp.json" in w for w in report.warnings)

    report = _run(tmp_path, yes=True, mcp=True)
    assert _actions(report)[".mcp.json"] == "update"
    assert (
        json.loads((tmp_path / ".mcp.json").read_text())["mcpServers"]["voiceqa"] == init.MCP_ENTRY
    )


@pytest.mark.parametrize("content", ["{not json", '{"mcpServers": []}', "[]"])
def test_unreadable_mcp_json_is_left_alone(tmp_path: Path, content: str) -> None:
    (tmp_path / ".mcp.json").write_text(content)
    report = _run(tmp_path, yes=True, mcp=True)
    assert _actions(report)[".mcp.json"] == "skip"
    assert (tmp_path / ".mcp.json").read_text() == content


def test_rerun_is_idempotent(tmp_path: Path) -> None:
    _make(tmp_path, REACT_EXPRESS)
    init.run(tmp_path)
    before = _snapshot(tmp_path)
    report = _run(tmp_path)
    assert set(_actions(report).values()) == {"unchanged"}
    assert report.written == []
    assert _snapshot(tmp_path) == before


def test_edited_files_are_kept_unless_yes(tmp_path: Path) -> None:
    init.run(tmp_path)
    profile = tmp_path / ".voiceqa/profile.toml"
    profile.write_text(profile.read_text() + "\n# my note\n")
    edited = profile.read_text()

    report = _run(tmp_path)
    assert _actions(report)[".voiceqa/profile.toml"] == "skip"
    assert report.skipped == [".voiceqa/profile.toml"]
    assert profile.read_text() == edited

    report = _run(tmp_path, yes=True)
    assert _actions(report)[".voiceqa/profile.toml"] == "update"
    assert "# my note" not in profile.read_text()


def test_dry_run_writes_nothing(tmp_path: Path) -> None:
    _make(tmp_path, REACT_EXPRESS)
    (tmp_path / ".mcp.json").write_text('{"mcpServers": {"db": {"command": "db"}}}')
    before = _snapshot(tmp_path)
    report = init.run(tmp_path, dry_run=True, mcp=True)
    assert _snapshot(tmp_path) == before
    assert not (tmp_path / ".voiceqa").exists()
    assert set(report.written) == ALLOWED | {".mcp.json"}
    text = init.render(report)
    assert text.startswith("Dry run: nothing was written.")
    assert "create    .voiceqa/profile.toml" in text
    assert "update    .mcp.json" in text


def test_symlinked_target_is_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    project = tmp_path / "project"
    outside.mkdir()
    project.mkdir()
    (project / ".claude").symlink_to(outside, target_is_directory=True)
    report = init.run(project)
    assert _actions(report)[".claude/skills/voiceqa/SKILL.md"] == "skip"
    assert list(outside.iterdir()) == []


def test_render_lists_warnings_and_questions(tmp_path: Path) -> None:
    (tmp_path / ".mcp.json").write_text("{not json")
    text = init.render(init.run(tmp_path, mcp=True))
    assert "Warnings:\n  .mcp.json: not valid JSON" in text
    assert "Ask the user:\n  Which environment is production" in text


def test_not_a_directory(tmp_path: Path) -> None:
    with pytest.raises(NotADirectoryError):
        init.run(tmp_path / "missing")
