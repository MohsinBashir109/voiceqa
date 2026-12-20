import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from voiceqa import chrome, doctor
from voiceqa.chrome import ChromeError, Endpoint
from voiceqa.cli import app
from voiceqa.doctor import Check

runner = CliRunner()


def test_python_ok_and_too_old() -> None:
    assert doctor.check_python((3, 11, 0)).status == "ok"
    old = doctor.check_python((3, 10, 9))
    assert old.status == "fail"
    assert "3.10.9" in old.detail
    assert "3.11" in old.fix


def test_uv_found_and_missing() -> None:
    assert doctor.check_uv(lambda _: "/bin/uv") == Check("uv", "ok", "/bin/uv")
    missing = doctor.check_uv(lambda _: None)
    assert missing.status == "warn"
    assert missing.fix


def test_playwright_installed_and_missing() -> None:
    assert doctor.check_playwright(lambda _: True).status == "ok"
    missing = doctor.check_playwright(lambda _: False)
    assert missing.status == "fail"
    assert "voiceqa[browser]" in missing.fix


def test_chrome_found_and_missing(tmp_path: Path) -> None:
    found = doctor.check_chrome(lambda: tmp_path / "chrome")
    assert found.status == "ok"
    assert found.detail == str(tmp_path / "chrome")

    def not_installed() -> Path:
        raise ChromeError("Chrome for Testing is not installed")

    missing = doctor.check_chrome(not_installed)
    assert missing.status == "fail"
    assert missing.fix == "Run: playwright install chromium"


def test_test_browser_is_information_only(tmp_path: Path) -> None:
    idle = doctor.check_test_browser(tmp_path, lambda _: None)
    assert idle.status == "ok"
    assert "not running" in idle.detail

    endpoint = Endpoint("http://127.0.0.1:9222", "ws://127.0.0.1:9222/x", "Chrome/161")
    running = doctor.check_test_browser(tmp_path, lambda _: endpoint)
    assert running.status == "ok"
    assert "Chrome/161" in running.detail


def test_drivers_warn_with_the_matching_extra() -> None:
    checks = doctor.check_drivers(lambda module: module == "sqlalchemy")
    by_name = {c.name: c for c in checks}
    assert by_name["Driver sqlalchemy"].status == "ok"
    assert by_name["Driver psycopg"].status == "warn"
    assert "voiceqa[postgres]" in by_name["Driver psycopg"].fix
    assert "voiceqa[mysql]" in by_name["Driver pymysql"].fix


def test_profile_absent_valid_and_broken(tmp_path: Path) -> None:
    assert doctor.check_profile(tmp_path).status == "ok"

    profile = tmp_path / ".voiceqa" / "profile.toml"
    profile.parent.mkdir()
    profile.write_text('name = "shop"\n')
    assert doctor.check_profile(tmp_path).status == "ok"

    profile.write_text("name = \n")
    broken = doctor.check_profile(tmp_path)
    assert broken.status == "fail"
    assert str(profile) in broken.fix


def test_run_checks_covers_every_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chrome, "executable", lambda: tmp_path / "chrome")
    checks = doctor.run_checks(cwd=tmp_path, browser_profile=tmp_path / "no-browser")
    names = [c.name for c in checks]
    assert names[:5] == ["Python", "uv", "Playwright", "Chrome for Testing", "Test browser"]
    assert names[-5:] == [
        "Project profile",
        "E2E command",
        "Credentials",
        "Runs folder",
        "Old runs",
    ]
    assert len(checks) == 13


def test_credentials_counts_sources_and_names_missing_without_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert doctor.check_credentials(tmp_path).detail == "none needed"
    profile = tmp_path / ".voiceqa" / "profile.toml"
    profile.parent.mkdir()
    profile.write_text('[project]\nname = "shop"\n')
    assert doctor.check_credentials(tmp_path).detail == "none needed"

    profile.write_text('[project]\nname = "shop"\n[credentials]\nenv = ["SHOP_USER", "SHOP_PW"]\n')
    monkeypatch.setenv("SHOP_USER", "user-value-1")
    monkeypatch.delenv("SHOP_PW", raising=False)
    missing = doctor.check_credentials(tmp_path, keychain=lambda service, account: None)
    assert missing.status == "warn"
    assert missing.detail == "1 of 2 found; missing: SHOP_PW"
    assert "never ask for the value in chat" in missing.fix

    found = doctor.check_credentials(tmp_path, keychain=lambda service, account: "pw-value-2")
    assert found.status == "ok"
    assert found.detail == "2 of 2 found (SHOP_USER: env, SHOP_PW: keychain)"
    assert "value-" not in f"{missing}{found}"

    profile.write_text('[project]\nname = "shop"\n[credentials]\nfile = "/etc/creds.toml"\n')
    assert doctor.check_credentials(tmp_path).status == "warn"


def test_format_table_shows_fix_lines() -> None:
    table = doctor.format_table(
        [Check("uv", "ok", "/bin/uv"), Check("Py", "fail", "old", "upgrade")]
    )
    lines = table.splitlines()
    assert lines[0].startswith("OK")
    assert lines[1].startswith("FAIL")
    assert lines[2].strip() == "fix: upgrade"


@pytest.mark.parametrize(("status", "exit_code"), [("ok", 0), ("warn", 0), ("fail", 1)])
def test_cli_exit_code(monkeypatch: pytest.MonkeyPatch, status: str, exit_code: int) -> None:
    monkeypatch.setattr(doctor, "run_checks", lambda: [Check("x", status, "d")])  # type: ignore[arg-type]
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == exit_code
    assert "x" in result.output


def test_cli_json(monkeypatch: pytest.MonkeyPatch) -> None:
    checks = [Check("uv", "ok", "/bin/uv"), Check("Py", "fail", "old", "upgrade")]
    monkeypatch.setattr(doctor, "run_checks", lambda: checks)
    result = runner.invoke(app, ["doctor", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.output) == {
        "ok": False,
        "checks": [
            {"name": "uv", "status": "ok", "detail": "/bin/uv", "fix": ""},
            {"name": "Py", "status": "fail", "detail": "old", "fix": "upgrade"},
        ],
    }


def test_old_runs_in_the_project_are_reported_and_left_alone(tmp_path: Path) -> None:
    assert doctor.check_old_runs(tmp_path) == Check("Old runs", "ok", "none in the project")
    old = tmp_path / ".voiceqa" / "runs"
    run = old / "20261201T101010000Z-abcdef"
    (run / "steps").mkdir(parents=True)
    (run / "run.json").write_text("{}")
    (old / "20261202T101010000Z-123456").mkdir()
    (old / "e2e-junit.xml").write_text("<testsuites/>")
    before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))

    found = doctor.check_old_runs(tmp_path)
    assert found.status == "warn"
    assert found.detail == f"2 runs from an older voiceqa in {old}"
    assert "yourself" in found.fix
    assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*")) == before


def test_runs_folder_warns_when_the_desktop_syncs_to_icloud(
    tmp_path: Path, runs_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / doctor.ICLOUD_DESKTOP).mkdir(parents=True)
    project = tmp_path / "shop"
    project.mkdir()
    # Set: the runs go where the user chose, so iCloud does not matter.
    assert doctor.check_runs_folder(project, home) == Check(
        "Runs folder", "ok", str(runs_dir / "shop")
    )

    monkeypatch.delenv("VOICEQA_RUNS_DIR")
    synced = doctor.check_runs_folder(project, home)
    assert synced.status == "warn"
    assert synced.detail == "Desktop syncs to iCloud, so run evidence will upload there."
    assert synced.fix == "Turn off Desktop & Documents in iCloud if you do not want that."
    assert doctor.check_runs_folder(project, tmp_path / "other-home").status == "ok"
    assert not (home / "Desktop").exists()
