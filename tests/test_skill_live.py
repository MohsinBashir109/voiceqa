"""A dry rehearsal of the plugin skill on the example shop. Run with `pytest -m live`.

This test plays Claude following plugin/skills/voiceqa/SKILL.md literally: first run (doctor,
init dry run with sources, one question at a time, init, profile, baseline e2e), a watch run, a
deployed environment with no database, a bug report, and rule and known-answer sign-off.
"""

import asyncio
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import tomllib
import urllib.request
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

import pytest

from voiceqa import chrome
from voiceqa.checks import known, rules
from voiceqa.driver import Driver
from voiceqa.mcp_server import build

pytestmark = pytest.mark.live

ROOT = Path(__file__).parent.parent
SHOP = ROOT / "examples" / "shop"
SKILL = ROOT / "plugin" / "skills" / "voiceqa" / "SKILL.md"
VOICEQA = Path(sys.executable).parent / "voiceqa"
# The project files the skill may write; the e2e run's own caches are the project's business.
ALLOWED = (".voiceqa/", ".mcp.json", ".claude/skills/voiceqa/")
IGNORED = (".pytest_cache", "__pycache__", "test-results")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def _shop(db_path: Path) -> Iterator[str]:
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, str(SHOP / "app.py"), "--port", str(port), "--db", str(db_path)],
        env={**os.environ, "VOICEQA_SHOP_BUG": ""},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                urllib.request.urlopen(f"{url}/api/health", timeout=1).close()
                break
            except OSError:
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(f"the shop did not start on {url}") from None
                time.sleep(0.1)
        yield url
    finally:
        proc.terminate()
        proc.wait(timeout=5)


@pytest.fixture
async def browser(tmp_path: Path) -> AsyncIterator[Path]:
    profile = tmp_path / "browser"
    endpoint = await asyncio.to_thread(chrome.launch, profile, headless=True)
    assert endpoint.pid is not None
    yield profile
    os.killpg(endpoint.pid, signal.SIGTERM)


def _tree(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file() and not any(part in IGNORED for part in p.parts)
    }


def _outside(before: dict[str, bytes], after: dict[str, bytes]) -> set[str]:
    changed = {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}
    return {k for k in changed if not k.startswith(ALLOWED)}


def _bash(command: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PATH": f"{VOICEQA.parent}{os.pathsep}{os.environ['PATH']}"}
    return subprocess.run(
        ["bash", "-c", command], cwd=cwd, env=env, capture_output=True, text=True, timeout=60
    )


def _ref(snapshot: str, line: str) -> str:
    found = re.search(re.escape(line) + r"(?: \[\w+\])* \[ref=((?:f\d+)?e\d+)\]", snapshot)
    assert found, f"{line} not in snapshot:\n{snapshot}"
    return found.group(1)


def _failed(result: dict[str, Any]) -> list[str]:
    return [f["message"] for f in result["findings"] if f["status"] == "fail"]


def _clean(result: dict[str, Any]) -> None:
    assert result["ok"], result
    assert _failed(result) == [], result


def _driving(result: dict[str, Any]) -> dict[str, Any]:
    """What the skill reads first after every browser step: no pause, no stop, no refusal."""
    assert result["ok"], result
    assert not result.get("paused"), result
    assert not result.get("stopped"), result
    assert result.get("verdict") in (None, "allow"), result
    return result


def _sign_command() -> str:
    fence = re.search(r"```bash\n(.+?)\n```", SKILL.read_text("utf-8"), re.DOTALL)
    assert fence, "the skill shows the sign command in a bash block"
    return fence.group(1)


def _profile(url: str, db_path: Path) -> str:
    """The profile after step 6: init's file plus the user's answers to the questions."""
    return f"""# voiceqa project profile, written by `voiceqa init`. Edit freely.

[project]
name = "shop"
stack = ["python"]

[environments.dev]
url = "{url}"
database = "local"
writes = "allow"

[environments.staging]
url = "{url}"
database = "none"
writes = "observe"

[database.local]
url = "sqlite:///{db_path}"

[e2e]
command = "{sys.executable} -m pytest e2e -q --junitxml=.voiceqa/runs/e2e-junit.xml"
tests_dir = "e2e"
results = "junit"
junit_path = ".voiceqa/runs/e2e-junit.xml"
example_test = "e2e/test_shop.py"
"""


SNAPSHOT = """id = "small-order"
description = "An order of 100.00 or less gets no discount."
source = "the pricing rule in README.md, drafted at first run"

[request]
method = "POST"
path = "/api/orders"

[[request.body.items]]
product_id = 5
qty = 1

[[expected]]
api = "data.discount"
value = 0.0
format = "currency"

[[expected]]
api = "data.total"
value = 73.89
format = "currency"
"""

PROPOSED_RULE = """[[rules]]
id = "order-lines-have-quantity"
statement = "Every line of an order has a quantity of at least one."
status = "proposed"
scope = 'GET /api/orders/\\d+'

[rules.check]
type = "range"
keys = "qty"
min = 1
"""


async def test_the_skill_on_the_example_shop(
    tmp_path: Path, browser: Path, monkeypatch: pytest.MonkeyPatch, runs_dir: Path
) -> None:
    project = tmp_path / "shop"
    shutil.copytree(SHOP, project, ignore=shutil.ignore_patterns(*IGNORED))
    assert not (project / ".voiceqa" / "profile.toml").exists()
    # Claude Code starts the MCP server in the project folder.
    monkeypatch.chdir(project)
    db_path = tmp_path / "shop.db"
    with _shop(db_path) as url:
        drv = Driver(browser, headless=True, shots_dir=tmp_path / "shots", pointer_seconds=0)
        server = build(lambda: drv, wait_for_start=False)

        async def call(tool: str, **args: Any) -> dict[str, Any]:
            _, result = cast(tuple[Any, dict[str, Any]], await server.call_tool(tool, args))
            return result

        try:
            await _first_run(project, url, db_path, call)
            await _watch(url, call)
            await _deployed(url, call)
            await _bug_and_sign_off(project, call)
        finally:
            await drv.close()

    # Runs live under VOICEQA_RUNS_DIR. The profile's old in-project junit_path is redirected
    # there too, so nothing at all is written under .voiceqa/runs.
    assert not (SHOP / ".voiceqa" / "runs").exists()
    assert not (project / ".voiceqa" / "runs").exists()
    runs = sorted((runs_dir / "shop").glob("*/index.html"))
    assert len(runs) == 2
    index = (runs_dir / "index.html").read_text()
    assert all(f"shop/{page.parent.name}/index.html" in index for page in runs)


async def _first_run(project: Path, url: str, db_path: Path, call: Any) -> None:
    before = _tree(project)

    # 1. doctor(): no fail; no profile yet is expected.
    checked = await call("doctor")
    assert checked["ok"], checked
    profile_check = next(c for c in checked["checks"] if c["name"] == "Project profile")
    assert profile_check["detail"].startswith("none"), profile_check

    # 2. voiceqa init --dry-run . writes nothing and lists the questions.
    dry = _bash("voiceqa init --dry-run .", project)
    assert dry.returncode == 0, dry.stderr
    assert "Dry run: nothing was written." in dry.stdout
    assert _tree(project) == before
    detected, asked_text = dry.stdout.split("Ask the user:\n", 1)
    asked = asked_text.strip().splitlines()

    # 4. Every detected value names the file it came from.
    assert "dev_url: " in detected
    assert "(from " in detected.split("dev_url: ", 1)[1].splitlines()[0], detected

    # 5. One question per message; the user names the local database, init never picks one.
    assert asked, dry.stdout
    assert any("local database" in q for q in asked), asked

    # 6. voiceqa init . then the profile with the answers.
    real = _bash("voiceqa init .", project)
    assert real.returncode == 0, real.stderr
    assert (project / ".claude/skills/voiceqa/SKILL.md").read_text().count("# voiceqa in ") == 1
    (project / ".voiceqa/profile.toml").write_text(_profile(url, db_path))
    checked = await call("doctor")
    assert checked["ok"], checked
    statuses = {c["name"]: c["status"] for c in checked["checks"]}
    assert statuses["Project profile"] == statuses["E2E command"] == "ok", checked

    # 7. Draft only the obvious: a proposed rule and an unsigned snapshot.
    (project / ".voiceqa/catalog/rules/orders.toml").write_text(PROPOSED_RULE)
    snapshots = project / ".voiceqa/known-answers/snapshots"
    snapshots.mkdir()
    (snapshots / "small-order.toml").write_text(SNAPSHOT)

    # 8. run_e2e() once as the baseline. A failure here is reported as already there, not
    # asserted away: the shop's order test can time out on a busy machine.
    baseline = await call("run_e2e")
    assert "error" not in baseline, baseline
    assert baseline["totals"]["tests"] >= 10, baseline
    assert baseline["totals"]["failures"] == len(baseline["failures"]), baseline
    assert _outside(before, _tree(project)) == set()


async def _watch(url: str, call: Any) -> None:
    plan = ["Open the products", "Filter books", "Open order 1", "Check the flow"]
    started = await call(
        "run_start", goal="Check the books and an order", environment="dev", plan=plan
    )
    assert started["ok"], started
    assert (started["database"], started["writes"]) == ("local", "allow")

    assert (await call("run_step", step=1))["ok"]
    _driving(await call("browser_open", url=f"{url}/#/products"))

    assert (await call("run_step", step=2))["ok"]
    snap = (await call("browser_snapshot"))["untrusted_page_text"]
    _driving(await call("browser_select", ref=_ref(snap, 'combobox "Category"'), option="books"))
    listed = await call("check_api")
    _clean(listed)
    paged = await call("check_api", paginate="/api/products?category=books")
    _clean(paged)

    # The user adds a step: the skill replaces the plan and goes on.
    plan = [*plan[:3], "Check the total in the database", plan[3]]
    assert (await call("run_plan", steps=plan))["ok"]
    assert (await call("run_step", step=3))["ok"]
    _driving(await call("browser_open", url=f"{url}/#/orders/1"))
    _driving(await call("browser_wait", text="Total"))
    detail = await call("check_consistency")
    _clean(detail)
    assert detail["maps"] == ["Order detail"], detail
    named = await call("check_consistency", screen="Order detail")
    _clean(named)

    assert (await call("run_step", step=4))["ok"]
    rows = await call(
        "db_query", sql="SELECT total_cents FROM orders WHERE id = :id", params={"id": 1}
    )
    assert rows["ok"], rows
    assert len(rows["untrusted_rows"]) == 1, rows

    assert (await call("run_step", step=5))["ok"]
    # The drafted rule is still proposed, so it can only warn.
    checked_rules = await call("check_rules")
    _clean(checked_rules)
    ui = await call("check_ui")
    _clean(ui)
    answers = await call("check_known")
    _clean(answers)
    by_case = {f["message"].split(":")[0]: f["status"] for f in answers["findings"]}
    assert by_case == {"order-discount": "pass", "small-order (snapshot, not signed off)": "pass"}
    assert (await call("run_summary"))["steps"]

    ended = await call("run_end", outcome="passed", summary="Books listed, order 1 consistent.")
    assert ended["ok"], ended
    assert Path(ended["report"]).is_file()
    assert Path(ended["page"]).is_file()
    assert "consistency" in ended["findings"]
    assert "known" in ended["findings"]


async def _deployed(url: str, call: Any) -> None:
    plan = ["Open order 1", "Try to delete it", "Check the products"]
    # A deployed environment has no database, so nothing is asked.
    started = await call(
        "run_start", goal="Look at order 1", environment="staging", plan=plan, dry_run=True
    )
    assert started["ok"], started
    assert (started["writes"], started["dry_run"], started["database"]) == (
        "observe",
        True,
        "none",
    )

    assert (await call("run_step", step=1))["ok"]
    _driving(await call("browser_open", url=f"{url}/#/orders/1"))
    assert (await call("run_step", step=2))["ok"]
    _driving(await call("browser_wait", text="Delete order"))
    snap = (await call("browser_snapshot"))["untrusted_page_text"]
    refused = await call("browser_click", ref=_ref(snap, 'button "Delete order"'))
    assert refused.get("verdict") == "deny" or "would_ask" in refused, refused
    assert not refused.get("paused")
    assert not refused.get("stopped")

    assert (await call("run_step", step=3))["ok"]
    _driving(await call("browser_open", url=f"{url}/#/products"))
    assert (await call("check_api"))["ok"]
    no_db = await call("db_query", sql="SELECT 1")
    assert not no_db["ok"]
    assert no_db["fix"]
    observed = await call("check_known")
    _clean(observed)
    ended = await call("run_end", outcome="passed", summary="Delete refused on staging.")
    assert ended["ok"], ended


async def _bug_and_sign_off(project: Path, call: Any) -> None:
    filed = await call(
        "report_bug",
        title="Rehearsal report",
        summary="Written by the skill rehearsal; app.py:1.",
        steps=["Open order 1"],
        expected="Delete is refused on staging",
        actual="Delete is refused on staging",
        evidence=[],
    )
    assert filed["ok"], filed
    assert Path(filed["report"]).is_file()
    assert filed["report"].startswith(str(project / ".voiceqa" / "bugs"))

    # Accept a rule by id: only its status changes.
    rule_file = project / ".voiceqa/catalog/rules/orders.toml"
    rule_file.write_text(rule_file.read_text().replace('"proposed"', '"accepted"', 1))
    accepted = {r.id: r.status for r in rules.load_rules(project)}
    assert accepted["order-lines-have-quantity"] == "accepted"

    # Sign a snapshot with the skill's own command, once the user says who signs.
    command = _sign_command().replace("ID", "small-order").replace("NAME OF SIGNER", "Rehearsal")
    signed = _bash(command, project)
    assert signed.returncode == 0, signed.stderr
    assert not (project / ".voiceqa/known-answers/snapshots/small-order.toml").exists()
    case = tomllib.loads((project / ".voiceqa/known-answers/small-order.toml").read_text())
    assert case["signed_by"] == "Rehearsal"
    assert {c.id: c.signed for c in known.load_cases(project)}["small-order"]
