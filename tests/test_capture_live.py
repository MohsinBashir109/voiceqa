"""The recorder against a real Chrome for Testing and a local page. Run with `pytest -m live`."""

import asyncio
import json
import os
import signal
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from playwright.async_api import async_playwright

from voiceqa import chrome
from voiceqa.capture import NetworkCall, Recorder
from voiceqa.redact import REDACTED

pytestmark = pytest.mark.live

INDEX = b"""<!doctype html><title>shop</title>
<button id="load">Load</button> <button id="save">Save</button> <button id="boom">Boom</button>
<button id="leave">Leave</button> <button id="finish">Finish</button>
<button id="popup">Popup</button>
<script>
fetch('/api/boot');
load.onclick = () => fetch('/api/items?page=2&token=abc',
  {headers: {Authorization: 'Bearer abcdefghijklmnop'}});
save.onclick = () => fetch('/api/items', {method: 'POST',
  headers: {'Content-Type': 'application/json'},
  body: JSON.stringify({name: 'pen', password: 'hunter22'})});
boom.onclick = () => {
  console.error('save failed: Bearer abcdefghijklmnop');
  setTimeout(() => { throw new Error('kaboom'); });
};
leave.onclick = () => fetch('/api/slow').then(() => { location.href = '/other.html'; });
// Save, then go to the list: the POST body is read only after the page has moved on.
finish.onclick = () => fetch('/api/done', {method: 'POST', body: JSON.stringify({name: 'cap'})})
  .then(r => r.json()).then(() => { location.href = '/other.html'; });
popup.onclick = () => window.open('/other.html');
</script>"""
OTHER = b"<!doctype html><title>other</title><script>fetch('/api/other')</script>"


class ShopHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/":
            self._send(200, INDEX, "text/html")
        elif path == "/other.html":
            self._send(200, OTHER, "text/html")
        elif path == "/api/items":
            body = {"items": [{"id": 1, "name": "pen"}], "access_token": "server-secret"}
            self._send(200, body, cookie="sid=abc123; Path=/")
        elif path == "/api/slow":
            # Headers first, body later: the page navigates away in between.
            payload = json.dumps({"slow": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.flush()
            time.sleep(0.5)
            self.wfile.write(payload)
        else:
            self._send(200, {"path": path})

    def do_POST(self) -> None:
        sent = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self._send(201, {"id": 7, "name": sent["name"]})

    def _send(
        self, status: int, body: Any, content_type: str = "application/json", cookie: str = ""
    ) -> None:
        payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def shop() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), ShopHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture
def browser(tmp_path: Path) -> Iterator[tuple[chrome.Endpoint, Path]]:
    profile = tmp_path / "profile"
    endpoint = chrome.launch(profile, headless=True)
    assert endpoint.pid is not None
    yield endpoint, profile
    os.killpg(endpoint.pid, signal.SIGTERM)


async def until(check: Callable[[], object], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "timed out waiting for the browser"
        await asyncio.sleep(0.05)


def done(rec: Recorder, path: str, method: str = "GET") -> list[NetworkCall]:
    return [
        c
        for c in rec.calls
        if urlsplit(c.url).path == path and c.method == method and c.finished is not None
    ]


async def test_records_a_person_clicking(
    browser: tuple[chrome.Endpoint, Path], shop: str, tmp_path: Path
) -> None:
    endpoint, profile = browser
    assert urlsplit(endpoint.ws_url).hostname == "127.0.0.1"
    assert chrome.find_running(profile) == chrome.Endpoint(
        endpoint.http_url, endpoint.ws_url, endpoint.browser
    )

    rec = Recorder()
    await rec.attach(endpoint.http_url)
    # The person (Freefall later) drives through a connection of its own.
    async with async_playwright() as p:
        person = await p.chromium.connect_over_cdp(endpoint.http_url)
        page = person.contexts[0].pages[0]

        rec.start_step("open")
        await page.goto(shop)
        await until(lambda: done(rec, "/api/boot"))

        rec.start_step("load items")
        await page.click("#load")
        await until(lambda: done(rec, "/api/items"))

        rec.start_step("save item")
        await page.click("#save")
        await until(lambda: done(rec, "/api/items", "POST"))

        rec.start_step("errors")
        await page.click("#boom")
        await until(lambda: rec.console and rec.errors)

        rec.start_step("reload")
        await page.reload()
        await until(lambda: len(done(rec, "/api/boot")) == 2)

        rec.start_step("new tab")
        async with page.context.expect_page() as popup_info:
            await page.click("#popup")
        await (await popup_info.value).wait_for_load_state()
        await until(lambda: done(rec, "/api/other"))

        rec.start_step("leave")
        await page.click("#leave")
        await until(lambda: len(done(rec, "/api/other")) == 2)

        rec.start_step("finish and leave")
        await page.goto(shop)
        await page.click("#finish")
        await until(lambda: len(done(rec, "/api/other")) == 3)

        shot = await rec.screenshot(tmp_path / "shot.png")
        rec.end_step()
        await rec.flush()
        await person.close()

    summary = rec.summary()
    (tmp_path / "summary.json").write_text(json.dumps(summary))
    api = [c for c in summary["calls"] if urlsplit(c["url"]).path.startswith("/api/")]
    assert [(c["method"], urlsplit(c["url"]).path, c["step"], c["tab"]) for c in api] == [
        ("GET", "/api/boot", "open", 1),
        ("GET", "/api/items", "load items", 1),
        ("POST", "/api/items", "save item", 1),
        ("GET", "/api/boot", "reload", 1),
        ("GET", "/api/other", "new tab", 2),
        ("GET", "/api/slow", "leave", 1),
        ("GET", "/api/other", "leave", 1),
        ("GET", "/api/boot", "finish and leave", 1),
        ("POST", "/api/done", "finish and leave", 1),
        ("GET", "/api/other", "finish and leave", 1),
    ]

    load, save = api[1], api[2]
    assert load["url"] == f"{shop}/api/items?page=2&token={REDACTED}"
    assert load["status"] == 200
    assert load["request_headers"]["authorization"] == REDACTED
    assert load["response_headers"]["set-cookie"] == REDACTED
    assert load["response_body"] == {
        "items": [{"id": 1, "name": "pen"}],
        "access_token": REDACTED,
    }
    assert save["status"] == 201
    assert save["request_headers"]["cookie"] == REDACTED
    assert save["request_body"] == {"name": "pen", "password": REDACTED}
    assert save["response_body"] == {"id": 7, "name": "pen"}

    # The navigation aborted the slow body: the call is kept and capture goes on.
    slow = api[5]
    assert (slow["status"], slow["failure"]) == (None, "net::ERR_ABORTED")
    # This body finished, then the page left before it was read: Chrome must still have it.
    finished = api[8]
    assert (finished["status"], finished["body_error"]) == (201, None)
    assert finished["response_body"] == {"id": 7, "name": "cap"}

    [console] = summary["console"]
    assert (console["level"], console["text"], console["step"]) == (
        "error",
        f"save failed: Bearer {REDACTED}",
        "errors",
    )
    [error] = summary["errors"]
    assert "kaboom" in error["message"]
    assert error["step"] == "errors"

    documents = [c for c in summary["calls"] if c["resource_type"] == "document"]
    assert [(urlsplit(c["url"]).path, c["step"]) for c in documents] == [
        ("/", "open"),
        ("/", "reload"),
        ("/other.html", "new tab"),
        ("/other.html", "leave"),
        ("/", "finish and leave"),
        ("/other.html", "finish and leave"),
    ]

    assert Path(shot.path).read_bytes().startswith(b"\x89PNG")
    assert summary["screenshots"][0]["step"] == "finish and leave"

    await rec.close()
    # Disconnecting leaves the browser running for the person.
    assert chrome.find_running(profile) is not None
