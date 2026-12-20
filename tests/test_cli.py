from pathlib import Path

import pytest
from typer.testing import CliRunner

from voiceqa import __version__, credentials, mcp_server
from voiceqa.cli import app

runner = CliRunner()


def test_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.output.strip() == f"voiceqa {__version__}"


def test_mcp_command_runs_server(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(mcp_server, "run", lambda: calls.append("run"))
    result = runner.invoke(app, ["mcp"])
    assert result.exit_code == 0
    assert calls == ["run"]


def test_init_dry_run_writes_nothing(tmp_path: Path) -> None:
    result = runner.invoke(app, ["init", str(tmp_path), "--dry-run"])
    assert result.exit_code == 0
    assert list(tmp_path.iterdir()) == []


def test_init_missing_folder(tmp_path: Path) -> None:
    result = runner.invoke(app, ["init", str(tmp_path / "nope")])
    assert result.exit_code == 2


def test_runs_list_empty_then_show_missing(tmp_path: Path) -> None:
    result = runner.invoke(app, ["runs", "list", "-C", str(tmp_path)])
    assert result.exit_code == 0
    assert "No runs yet." in result.output
    missing = runner.invoke(app, ["runs", "show", "nope", "-C", str(tmp_path)])
    assert missing.exit_code == 1


def test_e2e_run_without_profile_exits_2(tmp_path: Path) -> None:
    result = runner.invoke(app, ["e2e", "run", "--project", str(tmp_path)])
    assert result.exit_code == 2


def test_e2e_run_reports_missing_credentials_without_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(credentials, "keychain_get", lambda service, account: None)
    monkeypatch.setenv("SHOP_USER", "hunter2-user")
    monkeypatch.delenv("SHOP_PW", raising=False)
    profile = tmp_path / ".voiceqa" / "profile.toml"
    profile.parent.mkdir()
    profile.write_text(
        '[project]\nname = "shop"\n[e2e]\ncommand = "true"\n'
        '[credentials]\nenv = ["SHOP_USER", "SHOP_PW"]\n'
    )
    result = runner.invoke(app, ["e2e", "run", "--project", str(tmp_path)])
    assert result.exit_code == 1
    assert "SHOP_USER: env" in result.output
    assert "SHOP_PW: missing" in result.output
    assert "never ask for the value in chat" in result.output
    as_json = runner.invoke(app, ["e2e", "run", "--project", str(tmp_path), "--json"])
    assert as_json.exit_code == 1
    assert '"needs_input": "credentials"' in as_json.output
    assert "hunter2" not in result.output + as_json.output

    monkeypatch.setenv("SHOP_PW", "hunter2-pw")
    passed = runner.invoke(app, ["e2e", "run", "--project", str(tmp_path)])
    assert passed.exit_code == 0
    assert "hunter2" not in passed.output


def test_bug_file_rejects_unknown_sink(tmp_path: Path) -> None:
    report = tmp_path / "r.md"
    report.write_text("# Broken total\n")
    result = runner.invoke(app, ["bug", "file", str(report), "--sink", "jira", "-C", str(tmp_path)])
    assert result.exit_code == 2


def test_known_sign_refuses_a_file_outside_snapshots(tmp_path: Path) -> None:
    case = tmp_path / "case.toml"
    case.write_text("id = 'x'\n")
    result = runner.invoke(app, ["known", "sign", str(case), "--by", "Ana"])
    assert result.exit_code == 1
    assert "only a snapshot" in result.output


def test_runs_show_prints_the_run_page(tmp_path: Path) -> None:
    from voiceqa.store import RunStore

    run = RunStore(tmp_path).start("goal", "dev")
    unfinished = runner.invoke(app, ["runs", "show", run.id, "-C", str(tmp_path)])
    assert "Page:" not in unfinished.output
    run.end("passed")
    shown = runner.invoke(app, ["runs", "show", run.id, "-C", str(tmp_path)])
    assert shown.exit_code == 0
    assert f"Folder: {run.path}\nPage: {run.page}\n" in shown.output
