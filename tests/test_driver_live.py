"""The driver against a real Chrome for Testing and a local page. Run with `pytest -m live`."""

import asyncio
import json
import os
import re
import signal
import threading
from collections.abc import AsyncIterator, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlsplit

import pytest

from voiceqa import chrome
from voiceqa.driver import Driver
from voiceqa.gate import Policy, origin
from voiceqa.redact import REDACTED

pytestmark = pytest.mark.live

INDEX = b"""<!doctype html><title>shop</title>
<form id="f">
  <label>Name <input id="item"></label>
  <label>Password <input id="pw" type="password"></label>
  <select id="size" aria-label="Size"><option value="s">Small</option>
    <option value="l">Large</option></select>
  <button type="submit">Save</button>
</form>
<button id="boom">Boom</button>
<p id="out"></p>
<a href="/other.html">Other</a>
<script>
fetch('/api/boot');
f.onsubmit = (e) => {
  e.preventDefault();
  fetch('/api/items', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({name: item.value, password: pw.value, size: size.value})})
    .then(r => r.json()).then(j => { out.textContent = 'Saved ' + j.name; });
};
boom.onclick = () => { console.error('boom'); setTimeout(() => { throw new Error('kaboom'); }); };
</script>"""
OTHER = b"<!doctype html><title>other</title><h1>Other</h1><script>fetch('/api/other')</script>"
GATED = b"""<!doctype html><title>gated</title>
<button id="del">Delete</button>
<button id="dead">Nothing</button>
<button id="gql">Refresh</button>
<p id="out">ready</p>
<script>
del.onclick = () => fetch('/api/items/7', {method: 'DELETE'});
gql.onclick = () => fetch('/graphql', {method: 'POST',
  headers: {'Content-Type': 'application/json'}, body: JSON.stringify({query: '{ items { id } }'})})
  .then(() => { out.textContent = 'refreshed'; }, () => { out.textContent = 'blocked'; });
</script>"""


class ShopHandler(BaseHTTPRequestHandler):
    # Every non-GET request that reached the server, as (method, path).
    writes: ClassVar[list[tuple[str, str]]] = []

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/":
            self._send(INDEX, "text/html")
        elif path == "/other.html":
            self._send(OTHER, "text/html")
        elif path == "/gated.html":
            self._send(GATED, "text/html")
        else:
            self._send(json.dumps({"path": path}).encode())

    def do_POST(self) -> None:
        self.writes.append(("POST", urlsplit(self.path).path))
        sent = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self._send(json.dumps({"id": 7, "name": sent.get("name")}).encode(), status=201)

    def do_DELETE(self) -> None:
        self.writes.append(("DELETE", urlsplit(self.path).path))
        self._send(b"{}")

    def _send(
        self, payload: bytes, content_type: str = "application/json", status: int = 200
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def shop() -> Iterator[str]:
    ShopHandler.writes = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), ShopHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture
async def browser(tmp_path: Path) -> AsyncIterator[Path]:
    profile = tmp_path / "profile"
    # Off the event loop: finding the browser binary uses Playwright's sync API.
    endpoint = await asyncio.to_thread(chrome.launch, profile, headless=True)
    assert endpoint.pid is not None
    yield profile
    os.killpg(endpoint.pid, signal.SIGTERM)


@pytest.fixture
async def driver(browser: Path, tmp_path: Path) -> AsyncIterator[Driver]:
    drv = Driver(browser, headless=True, shots_dir=tmp_path, confirm_seconds=1)
    yield drv
    await drv.close()
    # Detaching must leave the browser running for the person watching it.
    assert chrome.find_running(browser) is not None


async def test_quit_closes_the_test_browser(tmp_path: Path, shop: str) -> None:
    profile = tmp_path / "profile"
    await asyncio.to_thread(chrome.launch, profile, headless=True)
    drv = Driver(profile, headless=True, shots_dir=tmp_path, pointer_seconds=0)
    assert (await drv.open(shop))["ok"]
    await drv.quit()
    for _ in range(100):
        if chrome.find_running(profile) is None:
            break
        await asyncio.sleep(0.05)
    assert chrome.find_running(profile) is None


def ref(snapshot: str, line: str) -> str:
    found = re.search(re.escape(line) + r"(?: \[\w+\])* \[ref=((?:f\d+)?e\d+)\]", snapshot)
    assert found, f"{line} not in snapshot:\n{snapshot}"
    return found.group(1)


def paths(result: dict[str, Any]) -> list[tuple[str, str, int | None]]:
    return [(c["method"], urlsplit(c["url"]).path, c["status"]) for c in result["calls"]]


async def test_claude_drives_a_local_page(driver: Driver, shop: str) -> None:
    refused = await driver.open("file:///etc/passwd")
    assert not refused["ok"]
    assert driver.recorder.context is None  # refused before the browser was touched

    opened = await driver.open(shop)
    assert opened["ok"], opened
    assert (opened["url"], opened["title"]) == (f"{shop}/", "shop")
    assert paths(opened) == [("GET", "/api/boot", 200)]

    snap = (await driver.snapshot())["untrusted_page_text"]
    assert (await driver.type(ref(snap, 'textbox "Name"'), "pen"))["ok"]
    assert (await driver.type(ref(snap, 'textbox "Password"'), "hunter22"))["ok"]
    selected = await driver.select(ref(snap, 'combobox "Size"'), "Large")
    assert selected["selected"] == ["l"]

    snap = (await driver.snapshot())["untrusted_page_text"]
    name = ref(snap, 'textbox "Name"')
    assert f"[ref={name}]: pen" in snap
    assert "hunter22" not in snap
    password = ref(snap, 'textbox "Password"')
    assert f"[ref={password}]: {REDACTED}" in snap

    save = ref(snap, 'button "Save"')
    saved = await driver.click(save)
    assert saved["ok"], saved
    [post] = saved["calls"]
    assert (post["method"], urlsplit(post["url"]).path, post["status"]) == (
        "POST",
        "/api/items",
        201,
    )
    assert json.loads(post["request_body"]) == {"name": "pen", "password": REDACTED, "size": "l"}
    assert json.loads(post["response_body"]) == {"id": 7, "name": "pen"}

    assert (await driver.wait_for("Saved pen", timeout=5))["ok"]
    missing = await driver.wait_for("never shown", timeout=0.3)
    assert not missing["ok"]

    page = await driver.recorder.active_page()
    # The highlight overlay is gone and left nothing behind in the page.
    assert (
        await page.evaluate("document.querySelectorAll('div[style*=\"2147483647\"]').length") == 0
    )

    boom = await driver.click(ref(snap, 'button "Boom"'))
    assert [e.split(" (")[0] for e in boom["console_errors"]] == ["boom"]
    assert boom["page_errors"] == ["kaboom"]

    left = await driver.click(role="link", name="Other")
    assert left["ok"], left
    assert left["title"] == "other"
    assert ("GET", "/api/other", 200) in paths(left)

    stale = await driver.click(save)
    assert not stale["ok"]
    assert "stale" in stale["error"]
    assert (await driver.wait_for(network_idle=True, timeout=5))["ok"]
    assert (await driver.press("Tab"))["ok"]
    shot = await driver.screenshot()
    assert Path(shot["path"]).stat().st_size > 0

    summary = driver.summary()
    json.dumps(summary)
    api = [
        (c["method"], urlsplit(c["url"]).path, c["step"])
        for c in summary["calls"]
        if urlsplit(c["url"]).path.startswith("/api/")
    ]
    assert api == [
        ("GET", "/api/boot", f"open {shop}"),
        ("POST", "/api/items", f"click {save}"),
        ("GET", "/api/other", "click link 'Other'"),
    ]


async def test_observe_blocks_writes_before_they_reach_the_server(browser: Path, shop: str) -> None:
    policy = Policy(writes="observe", origins=frozenset({origin(shop)}))
    drv = Driver(browser, policy=policy, headless=True, pointer_seconds=0)
    try:
        assert (await drv.open(shop))["ok"]
        snap = (await drv.snapshot())["untrusted_page_text"]
        assert (await drv.type(ref(snap, 'textbox "Name"'), "pen"))["ok"]
        saved = await drv.click(ref(snap, 'button "Save"'))
        assert (saved["ok"], saved["verdict"]) == (True, "allow")  # an ordinary submit
        assert [(b["method"], urlsplit(b["url"]).path) for b in saved["blocked_requests"]] == [
            ("POST", "/api/items")
        ]
        assert saved["no_effect"] is False

        assert (await drv.open(f"{shop}/gated.html"))["ok"]
        snap = (await drv.snapshot())["untrusted_page_text"]
        refreshed = await drv.click(ref(snap, 'button "Refresh"'))
        assert [b["method"] for b in refreshed["blocked_requests"]] == ["POST"]  # GraphQL too
        assert (await drv.wait_for("blocked", timeout=5))["ok"]
        denied = await drv.click(ref(snap, 'button "Delete"'))
        assert 'writes = "observe" refuses it' in denied["error"]
        assert ShopHandler.writes == []
    finally:
        await drv.close()


async def test_a_delete_button_is_refused_and_dry_run_changes_nothing(
    driver: Driver, shop: str
) -> None:
    assert (await driver.open(f"{shop}/gated.html"))["ok"]
    snap = (await driver.snapshot())["untrusted_page_text"]
    delete = ref(snap, 'button "Delete"')

    refused = await driver.click(delete)  # nobody answers the companion's question
    assert (refused["ok"], refused["verdict"], refused["answer"]) == (
        False,
        "needs_confirmation",
        "timeout",
    )
    assert refused["error"] == 'button "Delete" reads as "Delete": not done, no answer in time'
    assert "companion" not in refused  # it was shown

    asked = await driver.click(delete, dry_run=True)
    assert (asked["ok"], asked["verdict"]) == (True, "needs_confirmation")
    would = await driver.click(ref(snap, 'button "Refresh"'), dry_run=True)
    assert would["would_do"] == 'click button "Refresh"'
    assert would["calls"] == []
    assert (await driver.wait_for("ready", timeout=2))["ok"]  # the page never changed
    assert ShopHandler.writes == []


async def test_no_effect_tells_a_dead_button_from_a_live_one(driver: Driver, shop: str) -> None:
    assert (await driver.open(f"{shop}/gated.html"))["ok"]
    snap = (await driver.snapshot())["untrusted_page_text"]
    dead = await driver.click(ref(snap, 'button "Nothing"'))
    assert (dead["ok"], dead["no_effect"]) == (True, True)
    live = await driver.click(ref(snap, 'button "Refresh"'))
    assert live["no_effect"] is False
    assert ShopHandler.writes == [("POST", "/graphql")]


async def test_a_second_driver_is_refused_while_the_lock_is_held(
    driver: Driver, browser: Path, shop: str
) -> None:
    assert (await driver.open(shop))["ok"]
    second = Driver(browser, headless=True)
    refused = await second.snapshot()
    assert not refused["ok"]
    assert refused["error"].startswith("another voiceqa session is driving the test browser")
    await driver.close()
    assert (await second.snapshot())["ok"]
    await second.close()
