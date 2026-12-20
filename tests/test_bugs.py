import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from pydantic import ValidationError

from voiceqa.bugs import (
    BugError,
    BugReport,
    command_argv,
    file_command,
    file_github,
    file_report,
    read_title,
    to_markdown,
    write_markdown,
)
from voiceqa.profile import Bugs
from voiceqa.redact import REDACTED, remember_secrets

JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl"


def _report(**changes: Any) -> BugReport:
    fields: dict[str, Any] = {
        "title": "Cart total ignores the discount",
        "summary": "The order total shows the full price.",
        "steps": ["Open /cart", "Apply code SAVE10"],
        "expected": "Total 90.00",
        "actual": "Total 100.00",
        "environment": "dev, http://localhost:8000",
        "run_id": "20261220T101500123Z-abc123",
        "evidence": ["screens/step-2.png", "calls.json"],
    }
    return BugReport(**(fields | changes))


class FakeRun:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.result = (returncode, stdout, stderr)

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((argv, kwargs))
        code, out, err = self.result
        return subprocess.CompletedProcess(argv, code, out, err)


@pytest.fixture
def fake_run(monkeypatch: pytest.MonkeyPatch) -> FakeRun:
    fake = FakeRun(stdout="https://github.com/o/r/issues/7\n")
    monkeypatch.setattr(subprocess, "run", fake)
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    return fake


@pytest.fixture
def written(tmp_path: Path) -> Path:
    result = write_markdown(_report(), tmp_path)
    assert result.path is not None
    return result.path


def test_markdown_has_every_section() -> None:
    text = to_markdown(_report(regression_test="e2e/test_discount.py"))
    assert text.startswith("# Cart total ignores the discount\n")
    for heading in ("Steps to reproduce", "Expected", "Actual", "Environment", "Evidence"):
        assert f"## {heading}" in text
    assert "1. Open /cart\n2. Apply code SAVE10" in text
    assert "- `screens/step-2.png`" in text
    assert "`e2e/test_discount.py`" in text


def test_markdown_written_redacted(tmp_path: Path) -> None:
    result = write_markdown(_report(actual=f"Header Authorization: Bearer {JWT}"), tmp_path)
    assert result.done
    name = "20261220T101500123Z-abc123-cart-total-ignores-the-discount.md"
    expected = tmp_path / ".voiceqa" / "bugs" / name
    assert result.path == expected
    text = expected.read_text()
    assert JWT not in text
    assert "[REDACTED]" in text


def test_markdown_never_overwrites(tmp_path: Path) -> None:
    first = write_markdown(_report(), tmp_path).path
    second = write_markdown(_report(summary="again"), tmp_path).path
    planned = write_markdown(_report(), tmp_path, dry_run=True)
    assert first is not None
    assert second is not None
    assert second.name.endswith("-discount-2.md")
    assert "again" not in first.read_text()
    assert planned.path is not None
    assert planned.path.name.endswith("-discount-3.md")
    assert not planned.done
    assert not planned.path.exists()


def test_markdown_dry_run_creates_nothing(tmp_path: Path) -> None:
    result = write_markdown(_report(), tmp_path, dry_run=True)
    assert not result.done
    assert not (tmp_path / ".voiceqa").exists()


@pytest.mark.parametrize("link", [".voiceqa", ".voiceqa/bugs", "target"])
def test_markdown_refuses_symlinks(tmp_path: Path, link: str) -> None:
    project = tmp_path / "project"
    outside = tmp_path / "outside"
    outside.mkdir()
    (project / ".voiceqa/bugs").mkdir(parents=True)
    if link == "target":
        name = "20261220T101500123Z-abc123-cart-total-ignores-the-discount.md"
        (project / ".voiceqa/bugs" / name).symlink_to(outside / "x.md")
    else:
        target = project / link
        for child in sorted(target.rglob("*"), reverse=True):
            child.rmdir()
        target.rmdir()
        target.symlink_to(outside, target_is_directory=True)
    with pytest.raises(BugError, match="symlink"):
        write_markdown(_report(), project)
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"title": "two\nlines"}, "title"),
        ({"run_id": "../escape"}, "run_id"),
        ({"evidence": ["../secrets.txt"]}, "evidence"),
        ({"evidence": ["/etc/passwd"]}, "evidence"),
        ({"steps": []}, "steps"),
    ],
)
def test_report_rejects_bad_fields(changes: dict[str, Any], field: str) -> None:
    with pytest.raises(ValidationError, match=field):
        _report(**changes)


def test_github_without_confirmation_runs_nothing(written: Path, fake_run: FakeRun) -> None:
    for kwargs in ({}, {"dry_run": True}, {"dry_run": True, "confirmed": True}):
        result = file_github(written, written.parent, labels=["bug"], **kwargs)
        assert not result.done
        assert result.argv == [
            "gh", "issue", "create",
            "--title", "Cart total ignores the discount",
            "--body-file", str(written.resolve()),
            "--label", "bug",
        ]  # fmt: skip
    assert fake_run.calls == []


def test_github_posts_when_confirmed(written: Path, fake_run: FakeRun) -> None:
    result = file_github(written, written.parent, confirmed=True)
    assert result.done
    assert result.output == "https://github.com/o/r/issues/7"
    assert [argv[:3] for argv, _ in fake_run.calls] == [
        ["gh", "auth", "status"],
        ["gh", "issue", "create"],
    ]
    for _, kwargs in fake_run.calls:
        assert kwargs["cwd"] == written.parent
        assert "shell" not in kwargs


def test_gh_missing_says_how_to_fix(
    written: Path, fake_run: FakeRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("shutil.which", lambda name: None)
    with pytest.raises(BugError, match=r"not installed.*cli\.github\.com"):
        file_github(written, written.parent, confirmed=True)
    assert fake_run.calls == []


def test_gh_not_signed_in(written: Path, fake_run: FakeRun) -> None:
    fake_run.result = (1, "", "You are not logged into any GitHub hosts.")
    with pytest.raises(BugError, match="gh auth login"):
        file_github(written, written.parent, confirmed=True)
    assert len(fake_run.calls) == 1


def test_post_failure_is_redacted(written: Path, fake_run: FakeRun) -> None:
    calls = iter([(0, "", ""), (1, "", f"HTTP 401 Bearer {JWT}")])

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        code, out, err = next(calls)
        return subprocess.CompletedProcess(argv, code, out, err)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(subprocess, "run", run)
        with pytest.raises(BugError, match="exit 1") as exc:
            file_github(written, written.parent, confirmed=True)
    assert JWT not in str(exc.value)


def test_unredacted_report_is_refused(tmp_path: Path, fake_run: FakeRun) -> None:
    report = tmp_path / "hand.md"
    report.write_text(f"# Leak\n\ntoken {JWT}\n")
    with pytest.raises(BugError, match="secrets"):
        file_github(report, tmp_path, confirmed=True)
    assert fake_run.calls == []


def test_report_without_title(tmp_path: Path) -> None:
    report = tmp_path / "x.md"
    report.write_text("no heading\n")
    with pytest.raises(BugError, match="no title"):
        read_title(report)


def test_command_placeholder_cannot_inject() -> None:
    argv = command_argv(
        "tracker create --title {title} --body-file {report} --note 'from {title}'",
        "x; rm -rf ~ $(whoami) {report}",
        Path("/p/r.md"),
    )
    assert argv == [
        "tracker", "create",
        "--title", "x; rm -rf ~ $(whoami) {report}",
        "--body-file", "/p/r.md",
        "--note", "from x; rm -rf ~ $(whoami) {report}",
    ]  # fmt: skip


def test_command_dry_run_then_confirmed(written: Path, fake_run: FakeRun) -> None:
    written.write_text("# x; rm -rf ~\n\nbody\n")
    command = "tracker create --title {title} --body-file {report}"
    plan = file_command(written, written.parent, command)
    assert not plan.done
    assert plan.argv is not None
    assert plan.argv[3] == "x; rm -rf ~"
    assert fake_run.calls == []
    result = file_command(written, written.parent, command, confirmed=True)
    assert result.done
    argv, kwargs = fake_run.calls[0]
    assert argv == plan.argv
    assert "shell" not in kwargs


def test_command_missing_executable(
    written: Path, fake_run: FakeRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("shutil.which", lambda name: None)
    with pytest.raises(BugError, match="tracker: not found"):
        file_command(written, written.parent, "tracker {title}", confirmed=True)
    assert fake_run.calls == []


def test_command_unbalanced_quotes() -> None:
    with pytest.raises(BugError, match="cannot be split"):
        command_argv("tracker 'open", "t", Path("r.md"))


def test_file_report_uses_profile(written: Path, fake_run: FakeRun) -> None:
    plan = file_report("github", written, written.parent, Bugs(labels=["qa"]))
    assert plan.argv is not None
    assert plan.argv[-2:] == ["--label", "qa"]
    with pytest.raises(BugError, match=r"needs bugs\.command"):
        file_report("command", written, written.parent, Bugs())
    assert fake_run.calls == []


PLANTED = "Pl4nted-s3cret!"


def test_remembered_values_never_reach_any_sink(tmp_path: Path, fake_run: FakeRun) -> None:
    remember_secrets([PLANTED])
    encoded = quote(PLANTED, safe="")
    report = _report(
        title=f"Login fails for {PLANTED}",
        summary=f"Typed {PLANTED}",
        steps=[f"Open /login?pw={encoded}", f"Type {PLANTED}"],
        expected=f"no {PLANTED}",
        actual=f"saw {encoded}",
        environment=f"dev, http://ann:{encoded}@localhost:8000",
    )
    written = write_markdown(report, tmp_path)
    assert written.path is not None
    fake_run.result = (0, f"https://github.com/o/r/issues/7 {PLANTED}\n", "")
    results = [
        file_github(written.path, tmp_path),
        file_github(written.path, tmp_path, confirmed=True),
        file_command(written.path, tmp_path, "tracker --title {title} --file {report}"),
        file_command(
            written.path, tmp_path, "tracker --title {title} --file {report}", confirmed=True
        ),
    ]

    shown = written.path.read_text() + str(written.path)
    shown += "".join(f"{r.argv} {r.output}" for r in results)
    shown += "".join(str(argv) for argv, _ in fake_run.calls)
    for value in (PLANTED, encoded):
        assert value not in shown
    assert read_title(written.path) == f"Login fails for {REDACTED}"


def test_report_holding_a_remembered_value_is_never_sent(tmp_path: Path, fake_run: FakeRun) -> None:
    report = tmp_path / "hand.md"
    report.write_text(f"# Leak\n\npassword was {PLANTED}\n")
    remember_secrets([PLANTED])
    with pytest.raises(BugError, match="secrets"):
        file_github(report, tmp_path, confirmed=True)
    with pytest.raises(BugError, match="secrets"):
        file_command(report, tmp_path, "tracker {report}", confirmed=True)
    assert fake_run.calls == []
