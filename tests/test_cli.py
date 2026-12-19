import pytest
from typer.testing import CliRunner

from voiceqa import __version__, mcp_server
from voiceqa.cli import app

runner = CliRunner()


def test_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.output.strip() == f"voiceqa {__version__}"


def test_doctor_stub() -> None:
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 0
    assert "doctor: not implemented yet" in result.output


def test_mcp_command_runs_server(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(mcp_server, "run", lambda: calls.append("run"))
    result = runner.invoke(app, ["mcp"])
    assert result.exit_code == 0
    assert calls == ["run"]
