import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

import pytest
from typer.testing import CliRunner

from voiceqa import __version__
from voiceqa.capture import ConsoleEntry, NetworkCall, PageError
from voiceqa.cli import app as cli_app
from voiceqa.redact import REDACTED, remember_secrets
from voiceqa.store import (
    INDEX_NAME,
    PNG_SIGNATURE,
    RUNS_ENV,
    RunStore,
    StoreError,
    project_name,
    runs_root,
)

PNG = PNG_SIGNATURE + b"fake image data"
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJwbGFudGVkIn0.c2lnbmF0dXJlcGxhbnRlZA"


def api_call(at: float = 100.0, **fields: Any) -> NetworkCall:
    call = NetworkCall(
        id=1,
        time=at,
        method="POST",
        url="http://127.0.0.1:5173/api/orders?page=2",
        resource_type="fetch",
        tab=1,
        request_headers={"content-type": "application/json"},
        request_body={"item": "mug", "qty": 2},
        status=201,
        response_headers={"content-type": "application/json"},
        response_body={"id": 7, "total": 12.5},
        finished=at + 0.25,
    )
    for name, value in fields.items():
        setattr(call, name, value)
    return call


def all_text(folder: Path) -> str:
    return "\n".join(
        p.read_bytes().decode("utf-8", "replace") for p in folder.rglob("*") if p.is_file()
    )


def test_a_run_folder_holds_every_file_and_reads_as_plain_json(tmp_path: Path) -> None:
    store = RunStore(tmp_path)
    run = store.start("add a mug to the cart", "dev")
    document = NetworkCall(2, 99.0, "GET", "http://127.0.0.1:5173/", "document", 1, {}, status=200)
    step_file = run.add_step(
        "Click 'Add to cart'",
        dispatched=98.5,
        settled=101.0,
        calls=[document, api_call()],
        console=[ConsoleEntry(100.5, 1, "error", "cart failed", "app.js:3")],
        errors=[PageError(100.6, 1, "TypeError: x is undefined", "at app.js:9")],
        screenshots=[PNG],
        error="the button was covered",
    )
    run.add_check(
        "consistency", "fail", expected=12.5, actual=13, evidence=["api/001-post-api-orders.json"]
    )
    run.add_check("ui", "pass")
    info = run.end("failed", "Cart total disagrees with the API.")

    folder = store.root / run.id
    assert info.path == folder
    assert list(tmp_path.iterdir()) == []  # nothing is written in the project
    assert info.outcome == "failed"
    assert info.size_bytes > 0
    assert re.fullmatch(r"\d{8}T\d{9}Z-[0-9a-f]{6}", run.id)
    assert step_file == "steps/001-click-add-to-cart.json"
    assert sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()) == [
        "api/001-post-api-orders.json",
        "checks.json",
        "console.log",
        "index.html",
        "network.har",
        "report.md",
        "run.json",
        "screenshots/001-click-add-to-cart.png",
        "steps/001-click-add-to-cart.json",
    ]

    meta = json.loads((folder / "run.json").read_text())
    assert meta["goal"] == "add a mug to the cart"
    assert meta["environment"] == "dev"
    assert meta["outcome"] == "failed"
    assert meta["voiceqa_version"] == __version__
    assert meta["started"] <= meta["ended"]

    step = json.loads((folder / step_file).read_text())
    assert step["dispatched"] == "1970-01-01T00:01:38.500Z"
    assert step["first_request"] == "1970-01-01T00:01:39.000Z"
    assert step["settled"] == "1970-01-01T00:01:41.000Z"
    assert step["ok"] is False
    assert step["error"] == "the button was covered"
    assert [c["api"] for c in step["calls"]] == [None, "api/001-post-api-orders.json"]
    assert step["console"][0]["text"] == "cart failed"
    assert step["errors"][0]["message"] == "TypeError: x is undefined"
    assert step["screenshots"] == ["screenshots/001-click-add-to-cart.png"]

    api = json.loads((folder / "api/001-post-api-orders.json").read_text())
    assert api["step"] == step_file
    assert api["request"]["body"] == {"item": "mug", "qty": 2}
    assert api["response"]["body"] == {"id": 7, "total": 12.5}
    assert api["duration_ms"] == 250.0

    har = json.loads((folder / "network.har").read_text())["log"]
    assert har["version"] == "1.2"
    assert har["creator"] == {"name": "voiceqa", "version": __version__}
    entry = har["entries"][1]
    assert entry["request"]["queryString"] == [{"name": "page", "value": "2"}]
    assert json.loads(entry["request"]["postData"]["text"]) == {"item": "mug", "qty": 2}
    assert json.loads(entry["response"]["content"]["text"]) == {"id": 7, "total": 12.5}
    assert entry["response"]["content"]["mimeType"] == "application/json"
    assert "postData" not in har["entries"][0]["request"]

    checks = json.loads((folder / "checks.json").read_text())
    assert checks[0] == {
        "check": "consistency",
        "status": "fail",
        "expected": 12.5,
        "actual": 13,
        "evidence": ["api/001-post-api-orders.json"],
    }
    log = (folder / "console.log").read_text()
    assert "[error] cart failed (app.js:3)" in log
    assert "[pageerror] TypeError: x is undefined" in log

    report = (folder / "report.md").read_text()
    assert "Outcome: **failed**" in report
    assert "Cart total disagrees with the API." in report
    assert "| consistency | fail | 12.5 | 13 |" in report
    assert f"]({step_file}): 1 API calls, 1 console errors, 1 page errors" in report
    # Every relative link in the report points at a file in the folder.
    for link in re.findall(r"\]\(([^)]+)\)", report):
        assert (folder / link).is_file(), link


def test_mappings_work_like_capture_dataclasses(tmp_path: Path) -> None:
    run = RunStore(tmp_path).start("goal", "dev")
    step_file = run.add_step(
        "open",
        dispatched=1.0,
        calls=[{"time": 2.0, "method": "GET", "url": "http://h/api/a", "resource_type": "xhr"}],
        console=[{"time": 2.5, "level": "warning", "text": "slow", "source": ""}],
    )
    step = json.loads((run.path / step_file).read_text())
    assert step["calls"][0]["api"] == "api/001-get-api-a.json"
    assert step["settled"] is None
    assert step["ok"] is True
    with pytest.raises(TypeError, match="dataclass or a mapping"):
        run.add_step("bad", dispatched=1.0, calls=["GET /"])


def test_planted_secrets_never_reach_any_file(tmp_path: Path) -> None:
    planted = [
        "planted-token-111",
        "hunter2-planted",
        "session-cookie-planted",
        "apikey-planted-333",
        "bearer-secret-planted",
        "url-password-planted",
        JWT,
    ]
    store = RunStore(tmp_path)
    run = store.start(f"log in with {JWT}", "dev")
    call = api_call(
        url="http://user:url-password-planted@127.0.0.1/api/login?token=planted-token-111&x=1",
        request_headers={
            "Authorization": "Bearer bearer-secret-planted",
            "Cookie": "sid=session-cookie-planted",
            "X-Api-Key": "apikey-planted-333",
        },
        request_body={"user": "ann", "password": "hunter2-planted", "nested": [{"jwt": JWT}]},
        response_headers={"set-cookie": "sid=session-cookie-planted; HttpOnly"},
        response_body={"access_token": "planted-token-111", "note": f"Bearer {JWT}"},
        failure="net::ERR at http://h/cb#access_token=planted-token-111",
    )
    run.add_step(
        f"type password then Bearer bearer-secret-planted {JWT}",
        dispatched=99.0,
        calls=[
            call,
            api_call(resource_type="document", url="http://h/?api_key=apikey-planted-333"),
        ],
        console=[
            ConsoleEntry(
                100.0,
                1,
                "error",
                "GET http://h/api/me?token=planted-token-111 failed: Bearer bearer-secret-planted",
                "http://h/app.js?apikey=apikey-planted-333:1",
            )
        ],
        errors=[PageError(100.0, 1, f"bad {JWT}", "Basic bearer-secret-planted")],
        error=f"refused {JWT}",
    )
    run.add_check(
        "login",
        "warn",
        expected={"password": "hunter2-planted"},
        actual={"token": "planted-token-111"},
        evidence=[f"see {JWT}"],
    )
    run.end("passed", f"done with token http://h/?token=planted-token-111 and {JWT}")

    text = all_text(store.runs_root)
    assert REDACTED in text
    for secret in planted:
        assert secret not in text, secret


def test_ids_sort_by_start_and_the_index_lists_newest_first(tmp_path: Path) -> None:
    store = RunStore(tmp_path)
    ids = [store.start(f"goal {n}", "dev").id for n in range(3)]
    assert ids == sorted(ids)
    assert len(set(ids)) == 3
    listed = store.list()
    assert [r.id for r in listed] == ids[::-1]
    assert listed[0].outcome is None
    assert listed[0].ended is None
    assert listed[0].goal == "goal 2"


def test_reindex_rebuilds_from_folders_and_skips_everything_else(tmp_path: Path) -> None:
    store = RunStore(tmp_path)
    first = store.start("one", "dev")
    first.end("passed")
    second = store.start("two", "staging")
    second.end("stopped", "Stopped by the user.")
    root = store.root
    (root / "e2e-junit.xml").write_text("<testsuites/>")
    (root / "20990101T000000000Z-zzzzzz").mkdir()  # not a run id
    broken = root / "20000101T000000000Z-abcdef"
    broken.mkdir()
    (broken / "run.json").write_text("{not json")

    (root / INDEX_NAME).unlink()
    listed = store.list()  # a missing index is rebuilt
    assert [(r.id, r.outcome, r.environment) for r in listed] == [
        (second.id, "stopped", "staging"),
        (first.id, "passed", "dev"),
    ]
    assert all(r.size_bytes > 0 for r in listed)
    assert store.reindex() == 2


def test_get_reads_one_run_and_refuses_paths(tmp_path: Path) -> None:
    store = RunStore(tmp_path)
    assert store.list() == []
    assert not store.root.exists()  # reading creates nothing
    assert store.reindex() == 0
    assert store.prune() == []
    run = store.start("goal", "dev")
    info = store.get(run.id)
    assert info is not None
    assert (info.id, info.goal, info.outcome) == (run.id, "goal", None)
    assert store.get("../../etc") is None
    assert store.get("20000101T000000000Z-abcdef") is None


def test_an_ended_run_takes_nothing_more(tmp_path: Path) -> None:
    run = RunStore(tmp_path).start("goal", "dev")
    with pytest.raises(ValueError, match="outcome must be one of"):
        run.end("great")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="status must be one of"):
        run.add_check("x", "ok")  # type: ignore[arg-type]
    run.end("unverified")
    with pytest.raises(StoreError, match="has ended"):
        run.add_step("late", dispatched=1.0)
    with pytest.raises(StoreError, match="has ended"):
        run.end("passed")


def test_a_call_still_in_flight_is_rewritten_when_its_response_lands(tmp_path: Path) -> None:
    run = RunStore(tmp_path).start("search providers", "dev")
    call = api_call(status=None, response_headers={}, response_body=None, finished=None)
    step_file = run.add_step("type in search", dispatched=99.0, calls=[call])
    api_file = run.path / "api/001-post-api-orders.json"
    assert json.loads(api_file.read_text())["status"] is None

    landed = api_call()
    run.finish_call(landed)
    saved = json.loads(api_file.read_text())
    assert (saved["status"], saved["response"]["body"]) == (201, {"id": 7, "total": 12.5})
    assert saved["finished"] is not None
    assert saved["step"] == step_file
    assert json.loads((run.path / step_file).read_text())["calls"][0]["status"] == 201
    assert run.steps[0]["calls"][0]["status"] == 201

    run.finish_call(api_call(at=5.0))  # a call this run never saved is left alone
    run.end("passed")
    har = json.loads((run.path / "network.har").read_text())
    assert har["log"]["entries"][0]["response"]["status"] == 201
    run.finish_call(landed)  # after the run ended: nothing to rewrite, no error


def test_screenshots_must_be_png_and_files_are_copied(tmp_path: Path) -> None:
    run = RunStore(tmp_path).start("goal", "dev")
    source = tmp_path / "shot.png"
    source.write_bytes(PNG)
    assert run.add_screenshot(source, "Cart page") == "screenshots/001-cart-page.png"
    assert run.add_screenshot(str(source)) == "screenshots/002-screenshot.png"
    assert (run.path / "screenshots/001-cart-page.png").read_bytes() == PNG
    with pytest.raises(StoreError, match="PNG"):
        run.add_screenshot(b"<html>")


def test_a_symlinked_runs_root_or_project_folder_is_refused(
    tmp_path: Path, runs_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    linked_root = tmp_path / "linked-root"
    linked_root.symlink_to(outside)
    monkeypatch.setenv("VOICEQA_RUNS_DIR", str(linked_root))
    with pytest.raises(StoreError, match="is a symlink; voiceqa keeps runs only in a real folder"):
        RunStore(project)

    monkeypatch.setenv("VOICEQA_RUNS_DIR", str(runs_dir))
    (runs_dir / "project").symlink_to(outside)
    with pytest.raises(StoreError, match="symlink"):
        RunStore(project)
    assert list(outside.iterdir()) == []

    (tmp_path / "file-project").write_text("")
    with pytest.raises(StoreError, match="not a folder"):
        RunStore(tmp_path / "file-project")
    flat = tmp_path / "flat"
    flat.mkdir()
    (runs_dir / "flat").write_text("")
    with pytest.raises(StoreError, match="not a folder"):
        RunStore(flat)


def test_symlinks_inside_a_run_folder_are_not_written_through(tmp_path: Path) -> None:
    run = RunStore(tmp_path).start("goal", "dev")
    target = tmp_path / "target.json"
    target.write_text("keep")
    (run.path / "checks.json").symlink_to(target)
    with pytest.raises(StoreError, match="outside the run folder"):
        run.add_check("x", "pass")
    assert target.read_text() == "keep"

    index = run.store.index_path
    index.unlink()
    index.symlink_to(target)
    with pytest.raises(StoreError, match="symlink"):
        run.end("passed")
    assert target.read_text() == "keep"


def finished_runs(store: RunStore, count: int) -> list[str]:
    ids = []
    for n in range(count):
        run = store.start(f"goal {n}", "dev")
        run.add_screenshot(PNG + b"x" * 1000)
        ids.append(run.end("passed").id)
    return ids


def test_prune_keeps_the_newest_runs_by_count(tmp_path: Path) -> None:
    store = RunStore(tmp_path)
    ids = finished_runs(store, 5)
    junit = store.root / "e2e-junit.xml"
    junit.write_text("<testsuites/>")
    with pytest.raises(ValueError, match="at least 1"):
        store.prune(keep=0)
    assert store.prune(keep=2) == ids[:3]
    assert [r.id for r in store.list()] == ids[:2:-1]
    assert sorted(p.name for p in store.root.iterdir()) == sorted(
        [*ids[3:], INDEX_NAME, "e2e-junit.xml"]
    )
    assert store.prune(keep=2) == []


def test_prune_by_size_never_deletes_the_newest_run(tmp_path: Path) -> None:
    store = RunStore(tmp_path)
    ids = finished_runs(store, 3)
    newest_size = store.list()[0].size_bytes
    assert store.prune(keep=30, max_bytes=newest_size) == ids[:2]
    assert store.prune(keep=30, max_bytes=1) == []
    assert [r.id for r in store.list()] == ids[2:]


def test_prune_does_not_follow_a_symlinked_run_folder(tmp_path: Path) -> None:
    store = RunStore(tmp_path)
    ids = finished_runs(store, 2)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("keep")
    (store.root / "20000101T000000000Z-abcdef").symlink_to(outside)
    assert store.prune(keep=1) == ids[:1]
    assert (outside / "precious.txt").read_text() == "keep"


def test_the_index_is_a_plain_sqlite_table(tmp_path: Path) -> None:
    store = RunStore(tmp_path)
    run = store.start("goal", "dev")
    run.end("needs_input", "Which account?")
    with closing(sqlite3.connect(store.index_path)) as db:
        rows = db.execute("SELECT id, outcome, goal, environment, size_bytes FROM runs").fetchall()
    assert len(rows) == 1
    assert rows[0][:4] == (run.id, "needs_input", "goal", "dev")
    assert rows[0][4] > 0


def test_urls_already_redacted_or_malformed_are_stored_safely(tmp_path: Path) -> None:
    run = RunStore(tmp_path).start("goal", "dev")
    captured = "http://ann:[REDACTED]@127.0.0.1/api/me?token=[REDACTED]"  # as capture keeps it
    step_file = run.add_step(
        "open",
        dispatched=1.0,
        calls=[api_call(url=captured)],
        console=[ConsoleEntry(2.0, 1, "log", "bad http://[oops/x?token=leak-me-planted", "")],
    )
    run.end("passed")
    step = json.loads((run.path / step_file).read_text())
    assert step["calls"][0]["url"] == f"http://127.0.0.1/api/me?token={REDACTED}"
    assert step["calls"][0]["api"] == "api/001-post-api-me.json"
    assert step["console"][0]["text"] == f"bad http://[oops/x?{REDACTED}"
    assert "leak-me-planted" not in all_text(run.path)


PLANTED = "Pl4nted-s3cret!"


def planted_forms() -> list[bytes]:
    forms = [PLANTED, quote(PLANTED), quote(PLANTED, safe=""), quote_plus(PLANTED)]
    return [form.encode() for form in forms]


def test_remembered_values_never_reach_a_run_folder_or_the_index(tmp_path: Path) -> None:
    store = RunStore(tmp_path)
    run = store.start(f"log in as ann with {PLANTED}", "dev")
    # Written before the value is known: end() must clean these too.
    run.add_step(
        "type the password",
        dispatched=1.0,
        console=[ConsoleEntry(1.0, 1, "log", f"typed {PLANTED}", "app.js:1")],
    )
    (run.path / "e2e").mkdir()
    (run.path / "e2e" / "output.txt").write_text(f"login as ann {PLANTED}\n")
    (run.path / "e2e" / "junit.xml").write_text(f'<testcase name="{quote(PLANTED)}"/>\n')
    (run.path / "snapshot.json").write_text(json.dumps({"title": f"Hi {PLANTED}"}))
    (run.path / "partial.json").write_text(f'{{"cut": "{PLANTED}')

    remember_secrets([PLANTED])
    encoded = quote(PLANTED, safe="")
    login = api_call(
        url=f"http://127.0.0.1/api/login/{encoded}?q={quote_plus(PLANTED)}&page=2",
        request_headers={"content-type": "application/json", "x-note": PLANTED},
        request_body={"note": PLANTED, "form": f"user=ann&pw={quote_plus(PLANTED)}"},
        response_body={"echo": encoded},
        failure=f"net::ERR {PLANTED}",
    )
    run.add_step(
        f"log in with {PLANTED}",
        dispatched=2.0,
        calls=[login],
        console=[ConsoleEntry(2.0, 1, "error", f"GET /x?v={encoded}", f"http://h/{PLANTED}.js")],
        errors=[PageError(2.0, 1, f"bad {PLANTED}", f"at {encoded}")],
        screenshots=[PNG],
        error=f"refused {PLANTED}",
    )
    run.add_check("login", "fail", expected=PLANTED, actual={PLANTED: encoded}, evidence=[PLANTED])
    info = run.end("failed", f"done with {PLANTED}")

    files = [p for p in store.runs_root.rglob("*") if p.is_file()]
    assert store.index_path in files
    assert run.page in files
    blob = b"\n".join(p.read_bytes() for p in files)
    assert REDACTED.encode() in blob
    for form in planted_forms():
        assert form not in blob, form
        assert form.decode() not in "\n".join(map(str, files))
    json.loads((run.path / "network.har").read_text())
    assert info.goal == f"log in as ann with {REDACTED}"
    assert store.list()[0].goal == info.goal

    shown = CliRunner().invoke(cli_app, ["runs", "show", run.id, "-C", str(tmp_path)])
    listed = CliRunner().invoke(cli_app, ["runs", "list", "-C", str(tmp_path)])
    assert shown.exit_code == listed.exit_code == 0
    assert REDACTED in shown.output
    for form in planted_forms():
        assert form.decode() not in shown.output + listed.output


def test_the_runs_root_is_the_desktop_unless_the_environment_names_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    project = tmp_path / "shop"
    project.mkdir()
    monkeypatch.delenv(RUNS_ENV)
    monkeypatch.setenv("HOME", str(home))
    assert runs_root() == home / "Desktop" / "voiceqa-runs"
    store = RunStore(project)
    assert store.root == home / "Desktop" / "voiceqa-runs" / "shop"
    assert store.index_page == home / "Desktop" / "voiceqa-runs" / "index.html"
    assert not home.exists()  # resolving the root writes nothing

    monkeypatch.setenv(RUNS_ENV, "  ")
    assert runs_root() == home / "Desktop" / "voiceqa-runs"
    monkeypatch.setenv(RUNS_ENV, "~/evidence")
    assert runs_root() == home / "evidence"


def test_runs_never_live_in_the_project_and_old_runs_stay_untouched(
    tmp_path: Path, runs_dir: Path
) -> None:
    old = tmp_path / ".voiceqa" / "runs" / "20261201T101010000Z-abcdef"
    old.mkdir(parents=True)
    (old / "run.json").write_text('{"started": "2026-12-01T10:10:10.000Z", "goal": "old"}')
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    store = RunStore(tmp_path)
    run = store.start("goal", "dev")
    run.add_step("open", dispatched=1.0, screenshots=[PNG])
    run.end("passed")
    store.prune(keep=1)
    store.reindex()

    assert not store.root.is_relative_to(tmp_path)
    assert store.root.parent == runs_dir.resolve()
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    assert [r.id for r in store.list()] == [run.id]


@pytest.mark.parametrize(
    ("profile_name", "expected"),
    [
        ("shop", "shop"),
        ("My Shop (staging)", "My Shop (staging)"),
        ("../../etc/passwd", "etc-passwd"),
        (".hidden", "hidden"),
        ("..", "fallback-folder"),
        ("a/b\\c\x00d\x1be", "a-b-c-d-e"),
        ("   ", "fallback-folder"),
        ("x" * 200, "x" * 80),
    ],
)
def test_the_project_name_comes_from_the_profile_as_one_safe_segment(
    tmp_path: Path, profile_name: str, expected: str
) -> None:
    project = tmp_path / "fallback-folder"
    (project / ".voiceqa").mkdir(parents=True)
    escaped = json.dumps(profile_name)  # a TOML basic string accepts JSON's escapes
    (project / ".voiceqa" / "profile.toml").write_text(f"[project]\nname = {escaped}\n")
    assert project_name(project) == expected
    assert RunStore(project).root.name == expected


def test_the_project_name_falls_back_to_the_folder(tmp_path: Path) -> None:
    project = tmp_path / ".odd shop"
    (project / ".voiceqa").mkdir(parents=True)
    assert project_name(project) == "odd shop"
    (project / ".voiceqa" / "profile.toml").write_text("[project\nbroken")
    assert project_name(project) == "odd shop"
    (project / ".voiceqa" / "profile.toml").write_text("[project]\nname = 3\n")
    assert project_name(project) == "odd shop"
    nameless = tmp_path / "..."
    nameless.mkdir()
    assert project_name(nameless) == "project"
