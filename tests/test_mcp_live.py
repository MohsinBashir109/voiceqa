"""One spoken flow on the example shop, through the MCP tools. Run with `pytest -m live`.

Claude's part is played by this test: it starts a run, filters the books, checks them, places an
order, runs the known answers and ends the run, as the skill would after "buy two books".
"""

import asyncio
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

import pytest

from voiceqa import chrome
from voiceqa.driver import Driver
from voiceqa.mcp_server import build

pytestmark = pytest.mark.live

SHOP = Path(__file__).parent.parent / "examples" / "shop"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def _shop(db_path: Path, bug: str) -> Iterator[str]:
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, str(SHOP / "app.py"), "--port", str(port), "--db", str(db_path)],
        env={**os.environ, "VOICEQA_SHOP_BUG": bug},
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
    # Off the event loop: finding the browser binary uses Playwright's sync API.
    endpoint = await asyncio.to_thread(chrome.launch, profile, headless=True)
    assert endpoint.pid is not None
    yield profile
    os.killpg(endpoint.pid, signal.SIGTERM)


def _project(root: Path, url: str, db_path: Path) -> Path:
    shutil.copytree(SHOP / ".voiceqa", root / ".voiceqa")
    # The shop's "Place order" reads as a purchase; this environment lets it through unasked.
    (root / ".voiceqa" / "profile.toml").write_text(
        f"""[project]
name = "shop"

[environments.local]
url = "{url}"
database = "local"
writes = "allow"
confirm = false

[database.local]
url = "sqlite:///{db_path}"
"""
    )
    return root


def _ref(snapshot: str, line: str) -> str:
    found = re.search(re.escape(line) + r"(?: \[\w+\])* \[ref=((?:f\d+)?e\d+)\]", snapshot)
    assert found, f"{line} not in snapshot:\n{snapshot}"
    return found.group(1)


def _failed(result: dict[str, Any]) -> list[str]:
    return [f["message"] for f in result["findings"] if f["status"] == "fail"]


@pytest.mark.parametrize("bug", ["", "calc"])
async def test_a_spoken_flow_on_the_shop(
    tmp_path: Path, browser: Path, bug: str, runs_dir: Path
) -> None:
    db_path = tmp_path / "shop.db"
    with _shop(db_path, bug) as url:
        project = _project(tmp_path / "project", url, db_path)
        drv = Driver(browser, headless=True, shots_dir=tmp_path / "shots", pointer_seconds=0)
        server = build(lambda: drv, wait_for_start=False)

        async def call(tool: str, **args: Any) -> dict[str, Any]:
            _, result = cast(tuple[Any, dict[str, Any]], await server.call_tool(tool, args))
            return result

        try:
            started = await call(
                "run_start",
                goal="Filter the books and buy one",
                environment="local",
                plan=["Open the products", "Filter books", "Place an order", "Check the total"],
                project=str(project),
            )
            assert started["ok"], started
            assert started["database"] == "local"

            assert (await call("browser_open", url=f"{url}/#/products"))["ok"]
            snap = (await call("browser_snapshot"))["untrusted_page_text"]
            selected = await call(
                "browser_select", ref=_ref(snap, 'combobox "Category"'), option="books"
            )
            assert selected["ok"], selected
            assert any("category=books" in c["url"] for c in selected["calls"])

            api = await call("check_api", paginate="/api/products?category=books")
            assert api["ok"], api
            assert _failed(api) == []
            assert any("pages cover all 20" in f["message"] for f in api["findings"])
            rules = await call("check_rules")
            assert _failed(rules) == []
            assert any(f["message"].startswith("categories-never-mix") for f in rules["findings"])
            products = await call("check_consistency")
            assert products["maps"] == ["Product list"], products
            assert _failed(products) == []

            assert (await call("browser_open", url=f"{url}/#/products/5"))["ok"]
            added = await call("browser_click", role="button", name="Add to cart")
            assert added["ok"], added
            assert (await call("browser_open", url=f"{url}/#/cart"))["ok"]
            placed = await call("browser_click", role="button", name="Place order")
            assert placed["ok"], placed
            assert ("POST", 201) in [(c["method"], c["status"]) for c in placed["calls"]]
            order = await call("check_consistency")
            assert set(order["maps"]) == {"Order detail", "Place order"}, order
            assert _failed(order) == []

            answers = await call("check_known")
            outcome = "passed" if bug == "" else "failed"
            ended = await call("run_end", outcome=outcome, summary="Bought one book.")
        finally:
            await drv.close()

    [case] = answers["findings"]
    if bug == "":
        assert case["status"] == "pass", case
    else:
        assert case["status"] == "fail"
        assert case["actual"] == {"data.discount": 11.33, "data.total": 215.34}
    assert ended["ok"], ended
    assert f"known 1 {case['status']}" in ended["findings"]

    folder = Path(ended["folder"])
    assert len(list((folder / "steps").glob("*.json"))) >= 8
    assert len(list((folder / "api").glob("*.json"))) >= 5
    checks = json.loads((folder / "checks.json").read_text())
    assert {c["check"].split(":")[0] for c in checks} >= {"api", "rules", "consistency", "known"}
    failing = [c["check"] for c in checks if c["status"] == "fail"]
    assert failing == ([] if bug == "" else [f"known: {case['message']}"])
    report = (folder / "report.md").read_text()
    assert f"Outcome: **{outcome}**" in report
    assert (folder / "network.har").is_file()

    # The evidence is outside the project, and the viewer lists it.
    assert not (project / ".voiceqa" / "runs").exists()
    assert not (SHOP / ".voiceqa" / "runs").exists()
    assert folder.parent == runs_dir.resolve() / "shop"
    page = Path(ended["page"]).read_text()
    assert "<h2>API calls</h2>" in page
    assert '<img src="screenshots/' in page or not list((folder / "screenshots").glob("*.png"))
    index = Path(ended["index"]).read_text()
    assert f"shop/{folder.name}/index.html" in index
    assert "Filter the books and buy one" in index
