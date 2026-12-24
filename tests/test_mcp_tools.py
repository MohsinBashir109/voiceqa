"""The run tools of the MCP server, driven in process with a fake driver and a SQLite database."""

import asyncio
import contextlib
import http.client
import json
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import pytest

from voiceqa import control_page, credentials, credentials_page, doctor, mcp_server, redact
from voiceqa.capture import Captured, NetworkCall, Recorder, Screenshot, Step
from voiceqa.checks import Finding
from voiceqa.credentials_page import Submitted
from voiceqa.driver import Driver, DriverError
from voiceqa.gate import Policy
from voiceqa.mcp_server import build

ORIGIN = "http://127.0.0.1:8077"

PROFILE = """
[project]
name = "shop"

[environments.local]
url = "http://127.0.0.1:8077"
database = "local"
writes = "allow"

[environments.prod]
url = "https://shop.example.com"
database = "ask"
writes = "observe"

[environments.offline]
url = "http://127.0.0.1:8078"

[database.local]
url = "sqlite:///{db}"

[e2e]
command = "{python} -c 'raise SystemExit({code})'"

[bugs]
sinks = ["markdown", "command"]
command = "tracker create --title {{title}} --body-file {{report}}"
"""

PRODUCT_MAP = """
name = "Product list"
request = 'GET /api/products'
url = '#/products(\\?|$)'

[[fields]]
name = "Price"
selector = ".price"
api = "data.items[*].price"
format = "currency"
sql = "SELECT price_cents / 100.0 FROM products WHERE id = :id"
params = { id = "data.items[*].id" }
"""

ORDER_MAP = """
name = "Place order"
request = 'POST /api/orders'

[[fields]]
name = "Total"
api = "data.total"
format = "currency"
sql = "SELECT total_cents / 100.0 FROM orders WHERE id = :id"
params = { id = "data.id" }
"""

RULES = """
[[rules]]
id = "categories-never-mix"
statement = "A list filtered by category only holds that category."
status = "accepted"
scope = 'GET /api/products'
with_params = ["category"]

[rules.check]
type = "equals"
path = "data.items[*].category"
param = "category"
"""

CASE = """
id = "{id}"
description = "An order total."
source = "the pricing rule"
signed_by = "Dana"
signed_at = 2026-12-19

[request]
method = "{method}"
path = "{path}"

[[expected]]
api = "data.total"
value = 25.0
format = "currency"
"""


def body(data: Any) -> dict[str, Any]:
    return {"success": True, "statusCode": 200, "message": "ok", "data": data}


BOOKS = body(
    {
        "items": [
            {"id": 1, "name": "Atlas", "price": 12.5, "category": "books"},
            {"id": 2, "name": "Bonsai", "price": 3.0, "category": "books"},
        ],
        "total": 2,
        "pages": 1,
    }
)


def api_call(method: str, path: str, response: Any, status: int = 200) -> NetworkCall:
    now = time.time()
    return NetworkCall(
        0,
        now,
        method,
        f"{ORIGIN}{path}",
        "fetch",
        1,
        {},
        status=status,
        response_headers={"content-type": "application/json"},
        response_body=response,
        finished=now,
    )


class FakeLocator:
    def __init__(self, texts: list[str]) -> None:
        self.texts = texts

    async def all_inner_texts(self) -> list[str]:
        return self.texts

    def locator(self, selector: str) -> "FakeLocator":
        return self


@dataclass
class FakePage:
    url: str = f"{ORIGIN}/#/products?category=books"
    texts: dict[str, list[str]] = field(default_factory=dict)

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self.texts.get(selector, []))

    def get_by_text(self, text: str, exact: bool) -> FakeLocator:
        return FakeLocator(self.texts.get(text, []))


class FakeDriver:
    """Records a step per action like the real driver, and serves canned API responses."""

    def __init__(self) -> None:
        self.policy = Policy()
        self.on_step: Any = None
        self.recorder = Recorder()
        self.page = FakePage()
        self.next_calls: list[NetworkCall] = []
        self.plans: list[list[str]] = []
        self.responses: dict[tuple[str, str], tuple[int, Any]] = {}
        self.requests: list[tuple[str, str, Any]] = []
        self.answer = "allow"
        self.asked: list[str] = []
        self.reads: list[bool] = []
        self.hidden = 0
        self.halted = False
        self.quits = 0

    def use_policy(self, policy: Policy) -> None:
        self.policy = policy

    async def run_plan(self, steps: list[str]) -> dict[str, Any]:
        self.plans.append(steps)
        return {"ok": True, "plan": steps, "step": 1}

    async def open(self, url: str) -> dict[str, Any]:
        self.page.url = url
        return self._step(f"open {url}")

    async def click(self, ref: str | None, **options: Any) -> dict[str, Any]:
        return self._step(f"click {ref}", no_effect=not self.next_calls)

    def _step(self, name: str, **extra: Any) -> dict[str, Any]:
        step = Step(name, time.time() - 0.01, time.time() + 0.01)
        calls, self.next_calls = self.next_calls, []
        result = {"ok": True, "action": name, "url": self.page.url, **extra}
        if self.on_step is not None:
            self.on_step(step, Captured(calls, [], [], []), result)
        return result

    @contextlib.asynccontextmanager
    async def reading(self, *, navigate: bool = False) -> AsyncIterator[FakePage]:
        self.reads.append(navigate)
        if navigate and self.halted:
            raise DriverError("paused: you clicked in the test browser")
        yield self.page

    @contextlib.asynccontextmanager
    async def companion_hidden(self, page: Any = None) -> AsyncIterator[None]:
        self.hidden += 1
        yield

    async def request(self, method: str, url: str, body: Any = None) -> tuple[int, Any]:
        self.requests.append((method, url, body))
        return self.responses[(method, url)]

    async def ask(self, question: str) -> str:
        self.asked.append(question)
        return self.answer

    def summary(self) -> dict[str, Any]:
        return {"steps": []}

    async def quit(self) -> None:
        self.quits += 1


async def call(server: Any, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    # FastMCP annotates call_tool loosely; at runtime it returns (content, structured).
    _, structured = cast(tuple[Any, dict[str, Any]], await server.call_tool(tool, args))
    return structured


@dataclass
class Project:
    root: Path
    db: Path
    fake: FakeDriver
    server: Any

    async def call(self, tool: str, **args: Any) -> dict[str, Any]:
        return await call(self.server, tool, args)

    async def start(self, **args: Any) -> dict[str, Any]:
        started = await self.call(
            "run_start", goal="Check the books", environment="local", project=str(self.root), **args
        )
        assert started["ok"], started
        return started

    def write(self, rel: str, text: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


@pytest.fixture
def project(tmp_path: Path) -> Project:
    root = tmp_path / "shop"
    db = tmp_path / "shop.db"
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE products (id INTEGER PRIMARY KEY, price_cents INTEGER)")
        conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, total_cents INTEGER)")
        conn.executemany("INSERT INTO products VALUES (?, ?)", [(1, 1250), (2, 300)])
        conn.execute("INSERT INTO orders VALUES (7, 2500)")
    fake = FakeDriver()
    made = Project(root, db, fake, build(lambda: cast(Driver, fake), wait_for_start=False))
    made.write(
        ".voiceqa/profile.toml", PROFILE.format(db=db, python=sys.executable, code=0).strip()
    )
    made.write(".voiceqa/catalog/fields/products.toml", PRODUCT_MAP)
    made.write(".voiceqa/catalog/fields/orders.toml", ORDER_MAP)
    made.write(".voiceqa/catalog/rules/shop.toml", RULES)
    return made


def checks_file(started: dict[str, Any]) -> list[dict[str, Any]]:
    return cast(
        list[dict[str, Any]], json.loads((Path(started["folder"]) / "checks.json").read_text())
    )


def press(url: str, button: str) -> int:
    parts = urlsplit(url)
    conn = http.client.HTTPConnection("127.0.0.1", parts.port, timeout=5)
    headers = {"Origin": f"http://127.0.0.1:{parts.port}"}
    conn.request("POST", f"{parts.path}/{button}", body=b"", headers=headers)
    status = conn.getresponse().status
    conn.close()
    return status


async def test_driving_waits_for_start_on_the_run_page(project: Project, opened: list[str]) -> None:
    exited = threading.Event()
    server = build(lambda: cast(Driver, project.fake), exit_process=exited.set)
    args = {"goal": "Check the books", "environment": "local", "project": str(project.root)}
    started = await call(server, "run_start", args)
    assert started["ok"], started
    assert started["waiting_for_start"] is True
    [url] = opened
    assert url not in json.dumps(started)  # Claude never gets the page's address

    for tool, tool_args in [("browser_click", {"ref": "e1"}), ("browser_open", {"url": ORIGIN})]:
        refused = await call(server, tool, tool_args)
        assert refused["ok"] is False
        assert "Start voice QA" in refused["error"]
    assert project.fake.page.url != ORIGIN
    assert (await call(server, "run_plan", {"steps": ["Open", "Check"]}))["ok"]

    assert await asyncio.to_thread(press, url, "start") == 303
    assert (await call(server, "browser_click", {"ref": "e1"}))["ok"]

    assert await asyncio.to_thread(press, url, "off") == 200
    for _ in range(100):
        if exited.is_set():
            break
        await asyncio.sleep(0.02)
    assert exited.is_set()
    assert project.fake.quits == 1
    run = json.loads((Path(started["folder"]) / "run.json").read_text())
    assert run["outcome"] == "stopped"


async def test_run_end_closes_the_page_and_a_page_that_cannot_open_does_not_block(
    project: Project, opened: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    server = build(lambda: cast(Driver, project.fake))
    args = {"goal": "Check the books", "environment": "local", "project": str(project.root)}
    assert (await call(server, "run_start", args))["waiting_for_start"] is True
    assert (await call(server, "run_end", {"outcome": "passed", "summary": "ok"}))["ok"]
    with pytest.raises(ConnectionRefusedError):
        http.client.HTTPConnection("127.0.0.1", urlsplit(opened[0]).port, timeout=2).connect()

    monkeypatch.setattr(control_page, "open_default", lambda url: False)
    started = await call(server, "run_start", args)
    assert "waiting_for_start" not in started
    assert "could not open" in started["note"]
    assert (await call(server, "browser_click", {"ref": "e1"}))["ok"]


async def test_without_a_profile_every_tool_points_to_init(tmp_path: Path) -> None:
    server = build(lambda: cast(Driver, FakeDriver()))
    result = await call(
        server, "run_start", {"goal": "x", "environment": "local", "project": str(tmp_path)}
    )
    assert result["ok"] is False
    assert "no voiceqa profile" in result["error"]
    assert "voiceqa init" in result["fix"]
    missing = await call(server, "run_e2e", {"project": str(tmp_path / "nowhere")})
    assert missing["ok"] is False
    assert "is not a folder" in missing["error"]


async def test_a_run_starts_records_steps_and_ends(project: Project, runs_dir: Path) -> None:
    started = await project.start(plan=["Open the books", "Check them"], writes="observe")
    folder = Path(started["folder"])
    assert folder.parent.parent == runs_dir.resolve()
    assert started["database"] == "local"
    assert started["writes"] == "observe"
    assert started["plan"] == ["Open the books", "Check them"]
    assert project.fake.plans == [["Open the books", "Check them"]]
    assert project.fake.policy.writes == "observe"
    assert folder.is_dir()

    again = await project.call(
        "run_start", goal="again", environment="local", project=str(project.root)
    )
    assert again == {
        "ok": False,
        "error": again["error"],
        "fix": "Call run_end for it first: one run drives the test browser at a time.",
    }
    assert f"run {started['run_id']} is still open" in again["error"]

    project.fake.next_calls = [api_call("GET", "/api/products?category=books", BOOKS)]
    await project.call("browser_open", url=f"{ORIGIN}/#/products?category=books")
    [step] = list((folder / "steps").iterdir())
    assert json.loads(step.read_text())["calls"][0]["api"] == "api/001-get-api-products.json"

    summary = await project.call("run_summary")
    assert summary["page"] == str(folder / "index.html")
    ended = await project.call("run_end", outcome="passed", summary="Books look right.")
    assert ended["ok"]
    assert ended["folder"] == str(folder)
    assert ended["page"] == str(folder / "index.html")
    assert ended["index"] == str(runs_dir.resolve() / "index.html")
    assert (await project.call("run_summary"))["page"] == ended["page"]
    assert "Books look right." in Path(ended["page"]).read_text()
    assert folder.name in Path(ended["index"]).read_text()
    assert not (project.root / ".voiceqa" / "runs").exists()
    assert ended["findings"] == "1 steps recorded; no checks were run."
    assert (folder / "report.md").is_file()
    assert project.fake.policy == Policy()  # the driver's own policy again

    # Steps after the run are not recorded anywhere.
    await project.call("browser_open", url=f"{ORIGIN}/")
    assert len(list((folder / "steps").iterdir())) == 1
    closed = await project.call("check_rules")
    assert closed == {
        "ok": False,
        "error": "no run is open",
        "fix": "Start one with run_start first.",
    }


async def test_run_start_only_narrows(project: Project) -> None:
    looser = await project.call(
        "run_start", goal="x", environment="prod", database="none", writes="allow",
        project=str(project.root),
    )  # fmt: skip
    assert looser["ok"] is False
    assert "looser" in looser["error"]
    unknown = await project.call("run_start", goal="x", environment="qa", project=str(project.root))
    assert "environments: local, offline, prod" in unknown["error"]
    dry = await project.call(
        "run_start", goal="x", environment="offline", dry_run=True, project=str(project.root)
    )
    assert (dry["dry_run"], dry["writes"], dry["database"]) == (True, "observe", "none")
    assert project.fake.policy.dry_run


async def test_an_ask_environment_waits_for_the_users_database_choice(project: Project) -> None:
    root = str(project.root)
    asked = await project.call("run_start", goal="x", environment="prod", project=root)
    assert asked["ok"] is False
    assert asked["needs_input"] == "database"
    assert asked["choices"] == ["local", "none"]
    assert "Never choose for them" in asked["fix"]
    assert not (project.root / ".voiceqa" / "runs").exists()

    deployed = await project.call(
        "run_start", goal="x", environment="prod", database="deployed", project=root
    )
    assert deployed["ok"] is False
    assert "deployed database" in deployed["error"]
    assert "only local databases" in deployed["fix"]

    local = await project.call(
        "run_start", goal="x", environment="prod", database="local", project=root
    )
    assert local["database"] == "local"
    await project.call("run_end", outcome="passed", summary="")

    wider = await project.call(
        "run_start", goal="x", environment="offline", database="local", project=root
    )
    assert "is not allowed where the profile says" in wider["error"]


async def test_a_database_that_cannot_be_read_stops_the_start(project: Project) -> None:
    project.db.unlink()
    failed = await project.call(
        "run_start", goal="x", environment="local", project=str(project.root)
    )
    assert failed["ok"] is False
    assert "local database" in failed["error"]
    assert 'database="none"' in failed["fix"]
    started = await project.start(database="none")
    assert started["database"] == "none"


async def test_check_consistency_compares_screen_api_and_database(project: Project) -> None:
    started = await project.start()
    project.fake.page.texts = {".price": ["$12.50", "$3.00"]}
    project.fake.next_calls = [api_call("GET", "/api/products?category=books", BOOKS)]
    await project.call("browser_open", url=f"{ORIGIN}/#/products?category=books")

    result = await project.call("check_consistency")
    assert result["ok"]
    assert result["maps"] == ["Product list"]
    assert result["counts"] == {"pass": 1}
    [finding] = result["findings"]
    assert finding["message"] == (
        "Product list: Price: screen = API = database (2 values, currency not checked)"
    )
    assert finding["evidence"] == ["api/001-get-api-products.json"]
    assert project.fake.reads == [False]

    project.fake.page.texts = {".price": ["$12.40", "$3.00"]}
    failed = await project.call("check_consistency", screen="Product list")
    assert failed["counts"] == {"fail": 1}
    assert failed["findings"][0]["expected"] == {"data.items[0].price": 12.5}
    assert [c["status"] for c in checks_file(started)] == ["pass", "fail"]


async def test_check_consistency_reads_a_response_that_landed_after_its_step(
    project: Project,
) -> None:
    await project.start()
    project.fake.page.texts = {".price": ["$12.50", "$3.00"]}
    call = api_call("GET", "/api/products?category=books", BOOKS)
    call.status, call.response_body, call.finished = None, None, None
    project.fake.next_calls = [call]
    await project.call("browser_open", url=f"{ORIGIN}/#/products?category=books")

    call.status, call.response_body, call.finished = 200, BOOKS, time.time()
    assert project.fake.recorder.on_call is not None
    project.fake.recorder.on_call(call)
    result = await project.call("check_consistency")
    assert result["counts"] == {"pass": 1}, result["findings"]


async def test_check_consistency_picks_an_api_only_map_from_the_latest_step(
    project: Project,
) -> None:
    await project.start()
    project.fake.page.url = f"{ORIGIN}/#/orders/7"
    nothing = await project.call("check_consistency")
    assert nothing["findings"] == []
    assert "no field map matches" in nothing["note"]

    placed = body({"id": 7, "total": 25.0})
    project.fake.next_calls = [api_call("POST", "/api/orders", placed, 201)]
    await project.fake.click("e5")
    result = await project.call("check_consistency")
    assert result["maps"] == ["Place order"]
    assert result["findings"][0]["message"] == "Place order: Total: API = database (1 value)"

    refused = await project.call("check_consistency", screen="Checkout")
    assert refused["error"] == "no field map named 'Checkout'"
    assert refused["fix"] == "Field maps: Place order, Product list."


async def test_check_consistency_without_a_database_warns(project: Project) -> None:
    await project.start(database="none")
    project.fake.page.texts = {".price": ["$12.50", "$3.00"]}
    project.fake.next_calls = [api_call("GET", "/api/products?category=books", BOOKS)]
    await project.call("browser_open", url=f"{ORIGIN}/#/products?category=books")
    result = await project.call("check_consistency")
    assert result["database"] == "none"
    assert [f["status"] for f in result["findings"]] == ["warn", "pass"]
    assert "database not checked" in result["findings"][0]["message"]


async def test_check_api_checks_captured_lists_and_walks_pages(project: Project) -> None:
    started = await project.start()
    mixed = body({"items": [{"id": 1, "category": "books"}, {"id": 2, "category": "tools"}]})
    project.fake.next_calls = [
        api_call("GET", "/api/products?category=books", mixed),
        api_call("GET", "/api/config", body({"discount_percent": 10})),
        api_call("GET", "/api/products?sort=-price", BOOKS),
    ]
    await project.call("browser_open", url=f"{ORIGIN}/#/products")
    page = f"{ORIGIN}/api/products?category=books&page="
    project.fake.responses = {
        ("GET", f"{page}1"): (200, body({"items": [{"id": 1}, {"id": 2}], "total": 3, "pages": 2})),
        ("GET", f"{page}2"): (200, body({"items": [{"id": 3}], "total": 3, "pages": 2})),
    }

    result = await project.call(
        "check_api",
        paginate="/api/products?category=books",
        shown=[{"id": "1", "price": "$12.50"}],
        totals=[
            {
                "total": r"GET /api/products\?sort",
                "total_path": "data.total",
                "source": r"GET /api/products\?sort",
                "source_path": "data.items",
            },
            {"total": "GET /api/summary", "total_path": "x", "source": "GET", "source_path": "y"},
        ],
    )
    assert result["ok"], result
    assert result["lists_checked"] == 2
    messages = {f["message"].split(":")[0]: f["status"] for f in result["findings"]}
    assert messages["filter"] == "fail"
    assert messages["sort"] == "pass"
    assert messages["shown"] == "pass"
    assert messages["pagination"] == "pass"
    statuses = [f["status"] for f in result["findings"]]
    assert statuses == sorted(statuses, key=["fail", "warn", "pass"].index)
    walked = [f for f in result["findings"] if "pages cover all 3" in f["message"]]
    assert walked[0]["evidence"] == [
        "api/004-get-api-products.json",
        "api/005-get-api-products.json",
    ]
    assert [r[1] for r in project.fake.requests] == [f"{page}1", f"{page}2"]
    assert (Path(started["folder"]) / walked[0]["evidence"][1]).is_file()

    elsewhere = await project.call("check_api", paginate="https://other.example/api/x")
    assert "is not on http://127.0.0.1:8077" in elsewhere["error"]
    bad = await project.call("check_api", request="(")
    assert "is not a valid regex" in bad["error"]
    lacking = await project.call("check_api", totals=[{"total": "x"}])
    assert "lacks source, source_path, total_path" in lacking["error"]


async def test_check_api_reports_a_page_without_a_list(project: Project) -> None:
    await project.start()
    project.fake.responses = {("GET", f"{ORIGIN}/api/config?page=1"): (200, body({"a": 1}))}
    result = await project.call("check_api", paginate="/api/config")
    assert result["counts"] == {"warn": 1}
    assert result["findings"][0]["message"].startswith("pagination: http://127.0.0.1:8077")
    no_gets = await project.call("check_api", request="POST", shown=[{"id": 1}])
    assert "no captured GET call" in no_gets["error"]


async def test_check_rules_records_each_rule(project: Project) -> None:
    started = await project.start()
    mixed = body({"items": [{"id": 1, "category": "books"}, {"id": 2, "category": "tools"}]})
    project.fake.next_calls = [api_call("GET", "/api/products?category=books", mixed)]
    await project.call("browser_open", url=f"{ORIGIN}/#/products")
    result = await project.call("check_rules")
    by_rule = {f["message"].split(":")[0]: f["status"] for f in result["findings"]}
    assert by_rule["categories-never-mix"] == "fail"
    assert by_rule["generic-ids-unique"] == "pass"
    assert result["calls_checked"] == 1
    recorded = checks_file(started)
    assert {c["check"].split(":")[0] for c in recorded} == {"rules"}
    assert len(recorded) == len(result["findings"])

    project.write(".voiceqa/catalog/rules/broken.toml", "[[rules]]\nid = 1\n")
    broken = await project.call("check_rules")
    assert broken["ok"] is False
    assert "broken.toml" in broken["error"]
    assert broken["fix"] == "Fix the rule file in .voiceqa/catalog/rules/ as described."


async def test_check_ui_hides_the_companion_and_adds_dead_controls(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    from voiceqa.checks import ui

    seen: dict[str, Any] = {}

    async def crawl(page: Any, start: str, run: Any, **options: Any) -> list[Finding]:
        seen.update(start=start, hidden=project.fake.hidden, **options)
        page.url = f"{ORIGIN}/#/help"
        return [Finding("ui", "pass", f"route {start} loads, refreshes and fits")]

    monkeypatch.setattr(ui, "check_ui", crawl)
    started = await project.start()
    await project.fake.click("e9")  # nothing happened: a dead control
    result = await project.call("check_ui", start_url="/#/products", widths=[375])
    assert seen == {
        "start": f"{ORIGIN}/#/products",
        "hidden": 1,
        "routes": [],
        "widths": [375],
    }
    assert project.fake.reads == [True]
    assert result["counts"] == {"fail": 1, "pass": 1}
    assert result["findings"][0]["evidence"] == ["steps/001-click-e9.json"]
    assert result["tab_left_on"] == f"{ORIGIN}/#/help"
    assert len(checks_file(started)) == 2

    again = await project.call("check_ui")
    assert again["counts"] == {"pass": 1}  # the dead control was reported once
    assert seen["widths"] == ui.WIDTHS
    wide = await project.call("check_ui", widths=[100])
    assert "widths must be from 200" in wide["error"]
    away = await project.call("check_ui", start_url="https://other.example/")
    assert "is not on" in away["error"]
    project.fake.halted = True
    paused = await project.call("check_ui")
    assert paused["error"] == "paused: you clicked in the test browser"


async def test_check_known_sends_through_the_browser_and_never_confirms(project: Project) -> None:
    project.write(
        ".voiceqa/known-answers/discount.toml",
        CASE.format(id="discount", method="POST", path="/api/orders"),
    )
    project.write(
        ".voiceqa/known-answers/cancel.toml",
        CASE.format(id="cancel", method="DELETE", path="/api/orders/7"),
    )
    started = await project.start()
    project.fake.responses = {("POST", f"{ORIGIN}/api/orders"): (201, body({"total": 25.0}))}

    result = await project.call("check_known")
    by_case = {f["message"].split(":")[0]: f for f in result["findings"]}
    assert by_case["discount"]["status"] == "pass"
    assert by_case["discount"]["evidence"] == [
        f"POST {ORIGIN}/api/orders -> 201",
        "api/001-post-api-orders.json",
    ]
    assert by_case["cancel"]["status"] == "warn"
    assert "needs your confirmation; not sent" in by_case["cancel"]["message"]
    assert [r[0] for r in project.fake.requests] == ["POST"]
    assert (Path(started["folder"]) / "api" / "001-post-api-orders.json").is_file()

    project.fake.responses[("POST", f"{ORIGIN}/api/orders")] = (201, body({"total": 26.0}))
    failed = await project.call("check_known", case_id="discount")
    assert failed["counts"] == {"fail": 1}
    dry = await project.call("check_known", case_id="discount", dry_run=True)
    assert dry["dry_run"] is True
    assert "dry run, not sent" in dry["findings"][0]["message"]
    assert len(project.fake.requests) == 2
    unknown = await project.call("check_known", case_id="refund")
    assert unknown["fix"] == "Cases: cancel, discount."

    ended = await project.call("run_end", outcome="failed", summary="The total is off.")
    assert ended["findings"].startswith("2 steps, 4 findings: known 1 fail, 2 warn, 1 pass.")
    assert "Failing: known: discount: 1 of 1 values differ" in ended["findings"]


async def test_check_known_without_cases_says_so(project: Project) -> None:
    await project.start()
    result = await project.call("check_known")
    assert result["findings"] == []
    assert result["note"] == "no cases in .voiceqa/known-answers/"


async def test_db_query_reads_only_the_runs_database(project: Project) -> None:
    await project.start(database="none")
    refused = await project.call("db_query", sql="SELECT 1")
    assert refused["error"] == "this run has no database"
    await project.call("run_end", outcome="passed", summary="")

    await project.start()
    rows = await project.call(
        "db_query", sql="SELECT id, price_cents FROM products WHERE id = :id", params={"id": 2}
    )
    assert rows["ok"]
    assert (rows["columns"], rows["untrusted_rows"], rows["truncated"]) == (
        ["id", "price_cents"],
        [[2, 300]],
        False,
    )
    write = await project.call("db_query", sql="DELETE FROM products")
    assert write["ok"] is False
    assert "Only SELECT, WITH, EXPLAIN or SHOW" in write["error"]
    assert write["fix"] == "Send one SELECT, WITH, EXPLAIN or SHOW; nothing else runs."
    missing = await project.call("db_query", sql="SELECT nope FROM products")
    assert missing["ok"] is False
    assert "no such column" in missing["error"]


async def test_run_e2e_returns_totals_and_the_output_on_failure(project: Project) -> None:
    passed = await project.call("run_e2e", project=str(project.root))
    assert passed["ok"]
    assert passed["totals"]["tests"] == 0
    assert "output_tail" not in passed

    project.write(
        ".voiceqa/profile.toml",
        PROFILE.format(db=project.db, python=sys.executable, code=1).strip(),
    )
    await project.start()  # with a run open, its project is the default
    failed = await project.call("run_e2e")
    assert failed["ok"] is False
    assert failed["exit_code"] == 1
    assert failed["output_tail"] == ""

    project.write(".voiceqa/profile.toml", '[project]\nname = "shop"\n')
    none = await project.call("run_e2e")
    assert "has no [e2e] section" in none["error"]


async def test_run_e2e_keeps_its_junit_in_the_run_folder_never_the_project(
    project: Project,
) -> None:
    fixture = Path(__file__).parent / "fixtures" / "e2e" / "junit-cypress-login.xml"
    project.write("writer.py", f"import shutil, sys\nshutil.copy({str(fixture)!r}, sys.argv[1])\n")
    project.write(
        ".voiceqa/profile.toml",
        f'[project]\nname = "shop"\n[environments.local]\nurl = "{ORIGIN}"\n'
        f'[e2e]\ncommand = "{sys.executable} writer.py {{output}}"\nresults = "junit"\n',
    )
    before = sorted(p.relative_to(project.root) for p in project.root.rglob("*"))
    alone = await project.call("run_e2e", project=str(project.root))
    assert (alone["ok"], alone["totals"]["passed"]) == (True, 1)
    started = await project.start()
    for _ in range(2):
        ran = await project.call("run_e2e")
        assert ran["ok"], ran
    folder = Path(started["folder"])
    assert sorted(p.name for p in (folder / "e2e").iterdir()) == ["junit-001.xml", "junit-002.xml"]
    assert sorted(p.relative_to(project.root) for p in project.root.rglob("*")) == before


async def test_run_e2e_asks_for_missing_credentials_and_never_returns_values(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(credentials, "keychain_get", lambda service, account: None)
    monkeypatch.delenv("SHOP_E2E_PW", raising=False)
    project.write(
        "e2e.py",
        "import os, sys\n"
        "print('set' if os.environ.get('SHOP_E2E_PW') else 'unset')\n"
        "print(os.environ.get('SHOP_E2E_PW'))\n"
        "sys.exit(1)\n",
    )
    project.write(
        ".voiceqa/profile.toml",
        f'[project]\nname = "shop"\n[e2e]\ncommand = "{sys.executable} e2e.py"\n'
        '[credentials]\nenv = ["SHOP_E2E_PW"]\n',
    )
    missing = await project.call("run_e2e", project=str(project.root))
    assert missing["ok"] is False
    assert missing["needs_input"] == "credentials"
    assert missing["credentials"] == {
        "names": ["SHOP_E2E_PW"],
        "sources": {"SHOP_E2E_PW": "missing"},
        "missing": ["SHOP_E2E_PW"],
    }
    assert "never ask for values in chat" in missing["fix"]

    monkeypatch.setenv("SHOP_E2E_PW", "hunter2-value")
    ran = await project.call("run_e2e", project=str(project.root))
    assert ran["exit_code"] == 1
    assert ran["output_tail"].splitlines()[0] == "set"
    assert ran["credentials"]["sources"] == {"SHOP_E2E_PW": "env"}
    assert "hunter2" not in json.dumps([missing, ran])


TYPED = "typed-on-page-value"


@pytest.fixture
def needs_password(project: Project, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    monkeypatch.setattr(credentials, "keychain_get", lambda service, account: None)
    monkeypatch.delenv("SHOP_E2E_PW", raising=False)
    monkeypatch.setenv("SHOP_E2E_USER", "env-user-value")
    profile = project.root / ".voiceqa/profile.toml"
    profile.write_text(
        profile.read_text() + '\n[credentials]\nenv = ["SHOP_E2E_USER", "SHOP_E2E_PW"]\n'
    )
    asked: list[Any] = []
    yield asked
    redact.forget_secrets()


def page_answers(
    monkeypatch: pytest.MonkeyPatch, asked: list[Any], answer: Submitted | None
) -> None:
    def ask(found: credentials.Resolved) -> Submitted | None:
        asked.append(found)
        return answer

    monkeypatch.setattr(credentials_page, "ask", ask)


async def test_credentials_request_keeps_page_values_for_the_run_only(
    project: Project, needs_password: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    page_answers(
        monkeypatch, needs_password, Submitted({"SHOP_E2E_PW": TYPED}, ["SHOP_E2E_PW"], [])
    )
    started = await project.start()
    assert started["needs_input"] == "credentials"
    assert started["credentials"]["missing"] == ["SHOP_E2E_PW"]
    assert "credentials_request()" in started["fix"]
    assert "never ask for values in chat" in started["fix"]
    # Values resolve() found are remembered from run_start on.
    assert redact.redact_text("as env-user-value") == f"as {redact.REDACTED}"

    got = await project.call("credentials_request")
    assert got == {
        "ok": True,
        "credentials": {
            "names": ["SHOP_E2E_USER", "SHOP_E2E_PW"],
            "sources": {"SHOP_E2E_USER": "env", "SHOP_E2E_PW": "page"},
            "missing": [],
        },
        "saved_to_keychain": ["SHOP_E2E_PW"],
    }
    assert needs_password[0].missing == ["SHOP_E2E_PW"]

    opened = await project.call("browser_open", url=f"{ORIGIN}/#/login?hint={TYPED}")
    assert TYPED not in json.dumps(opened)
    assert redact.REDACTED in opened["url"]

    ran = await project.call("run_e2e")
    assert ran["ok"] is True
    assert ran["credentials"]["sources"]["SHOP_E2E_PW"] == "page"
    again = await project.call("credentials_request")
    assert again["ok"] is True
    assert len(needs_password) == 1

    await project.call("run_end", outcome="passed", summary="done")
    assert redact.redact_text(TYPED) == TYPED
    after = await project.call("run_e2e", project=str(project.root))
    assert after["needs_input"] == "credentials"


async def test_credentials_request_timeout_asks_to_try_again(
    project: Project, needs_password: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    page_answers(monkeypatch, needs_password, None)
    got = await project.call("credentials_request", project=str(project.root))
    assert got["ok"] is False
    assert got["fix"] == "Ask the user to fill the page, then call credentials_request again"
    assert got["credentials"]["missing"] == ["SHOP_E2E_PW"]
    missing = await project.call("run_e2e", project=str(project.root))
    assert missing["needs_input"] == "credentials"


async def test_credentials_request_with_nothing_missing_opens_no_page(
    project: Project, needs_password: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    page_answers(monkeypatch, needs_password, None)
    monkeypatch.setenv("SHOP_E2E_PW", "env-pw-value")
    got = await project.call("credentials_request", project=str(project.root))
    assert got["ok"] is True
    assert got["credentials"]["missing"] == []
    assert got["saved_to_keychain"] == []
    assert needs_password == []
    assert "env-pw-value" not in json.dumps(got)


async def test_credentials_request_without_a_credentials_section(project: Project) -> None:
    got = await project.call("credentials_request", project=str(project.root))
    assert got["ok"] is False
    assert "no [credentials] section" in got["error"]


async def test_report_bug_writes_markdown_and_posts_only_after_allow(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = {
        "title": "Discount is 5%",
        "summary": "Orders over 100 get 5% off.",
        "steps": ["Place an order over 100"],
        "expected": "10% off",
        "actual": "5% off",
    }
    nothing = await project.call("report_bug", project=str(project.root), **report)
    assert "no run for the report" in nothing["error"]

    posted: list[list[str]] = []

    def run(argv: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        posted.append(argv)
        return subprocess.CompletedProcess(argv, 0, "created #12", "")

    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(subprocess, "run", run)
    started = await project.start()

    written = await project.call("report_bug", evidence=["checks.json"], **report)
    assert written["sink"] == "markdown"
    text = Path(written["report"]).read_text()
    assert f"Run `{started['run_id']}`" in text
    assert "local (http://127.0.0.1:8077)" in text

    github = await project.call("report_bug", sink="github", **report)
    assert "is not in the profile's [bugs] sinks" in github["error"]

    planned = await project.call("report_bug", sink="command", **report)
    assert planned["posted"] is False
    assert planned["would_run"].startswith("tracker create --title 'Discount is 5%' --body-file")
    assert project.fake.asked == []

    project.fake.answer = "dont"
    declined = await project.call("report_bug", sink="command", post=True, **report)
    assert (declined["posted"], declined["not_posted"]) == (False, "you chose Don't")
    project.fake.answer = "unavailable"
    unseen = await project.call("report_bug", sink="command", post=True, **report)
    assert unseen["not_posted"] == "the companion cannot ask you on this page"
    assert posted == []

    project.fake.answer = "allow"
    done = await project.call("report_bug", sink="command", post=True, **report)
    assert (done["posted"], done["output"]) == (True, "created #12")
    assert project.fake.asked[-1] == "Post the bug report 'Discount is 5%' with command?"
    assert len(posted) == 1

    await project.call("run_end", outcome="failed", summary="")
    later = await project.call("report_bug", project=str(project.root), **report)
    assert f"{started['run_id']}-discount-is-5" in later["report"]
    bad = await project.call(
        "report_bug", evidence=["/etc/passwd"], project=str(project.root), **report
    )
    assert bad["ok"] is False
    assert "must be relative to the run folder" in bad["error"]


async def test_report_bug_without_a_browser_never_posts(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")

    def no_browser() -> Driver:
        raise RuntimeError("Playwright is missing")

    server = build(no_browser)
    result = await call(
        server,
        "report_bug",
        {
            "title": "t",
            "summary": "s",
            "steps": ["a"],
            "expected": "e",
            "actual": "a",
            "sink": "command",
            "post": True,
            "project": str(project.root),
        },
    )
    assert result["ok"] is False  # there is no run to point at, and no browser to ask in
    from voiceqa.store import RunStore

    RunStore(project.root).start("g", "local").end("failed")
    result = await call(
        server,
        "report_bug",
        {
            "title": "t",
            "summary": "s",
            "steps": ["a"],
            "expected": "e",
            "actual": "a",
            "sink": "command",
            "post": True,
            "project": str(project.root),
        },
    )
    assert result["not_posted"] == "the companion cannot ask you on this page"


async def test_doctor_returns_each_check(project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Path | None] = []

    def checks(cwd: Path | None = None) -> list[doctor.Check]:
        seen.append(cwd)
        return [doctor.Check("Python", "ok", "3.13"), doctor.Check("uv", "fail", "missing", "fix")]

    monkeypatch.setattr(doctor, "run_checks", checks)
    result = await project.call("doctor", project=str(project.root))
    assert result == {
        "ok": False,
        "checks": [
            {"name": "Python", "status": "ok", "detail": "3.13", "fix": ""},
            {"name": "uv", "status": "fail", "detail": "missing", "fix": "fix"},
        ],
    }
    assert seen == [project.root.resolve()]


async def test_unexpected_errors_come_back_as_dicts(project: Project) -> None:
    await project.start()

    async def broken(*args: Any, **kwargs: Any) -> tuple[int, Any]:
        raise RuntimeError("Bearer abcdefghijklmnop went wrong")

    project.fake.request = broken  # type: ignore[method-assign]
    result = await project.call("check_api", paginate="/api/products")
    assert result["ok"] is False
    assert "abcdefghijklmnop" not in result["error"]
    assert result["fix"] == mcp_server.GENERIC_FIX


async def test_a_step_that_cannot_be_kept_is_reported_at_the_end(
    project: Project, tmp_path: Path
) -> None:
    await project.start()
    not_png = tmp_path / "shot.png"
    not_png.write_bytes(b"GIF89a")
    shot = Screenshot(time.time(), 1, str(not_png), ORIGIN)
    project.fake.on_step(Step("screenshot", time.time()), Captured([], [], [], [shot]), {})
    ended = await project.call("run_end", outcome="error", summary="")
    assert ended["not_recorded"] == [
        "step 'screenshot' not recorded: screenshots must be PNG images"
    ]


async def test_consistency_ignores_the_calls_checks_sent_themselves(project: Project) -> None:
    await project.start()
    project.fake.page.texts = {".price": ["$12.50", "$3.00"]}
    project.fake.next_calls = [api_call("GET", "/api/products?category=books", BOOKS)]
    await project.call("browser_open", url=f"{ORIGIN}/#/products?category=books")
    walked = body({"items": [{"id": 9, "price": 1.0, "category": "books"}], "total": 1})
    project.fake.responses = {("GET", f"{ORIGIN}/api/products?page=1"): (200, walked)}
    await project.call("check_api", paginate="/api/products")

    result = await project.call("check_consistency")
    assert result["counts"] == {"pass": 1}
    assert result["findings"][0]["evidence"] == ["api/001-get-api-products.json"]


def test_browser_outside_a_run_is_observe_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from voiceqa import mcp_server
    from voiceqa.driver import Driver

    seen: dict[str, Any] = {}
    monkeypatch.setattr(Driver, "__init__", lambda self, **kw: seen.update(kw))
    mcp_server._default_driver()
    assert seen["policy"].writes == "observe"
