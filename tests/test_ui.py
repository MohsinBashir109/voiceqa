"""UI and navigation checks. Pure parts offline; the rest live against the example shop."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
from collections.abc import AsyncIterator, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar

import pytest

from voiceqa.checks import Finding, record
from voiceqa.checks.ui import (
    Load,
    dead_controls,
    framework_errors,
    load_problem,
    route_key,
    route_urls,
    routes_from_source,
    routes_in_project,
    screen_problem,
)
from voiceqa.store import Run, RunStore

SHOP = Path(__file__).resolve().parent.parent / "examples" / "shop" / "app.py"

ROUTER = """import { createBrowserRouter } from "react-router-dom";
export const router = createBrowserRouter([
  { path: "/", element: <Home /> },
  { path: '/orders', children: [{ path: ":id", element: <Order /> }] },
  { path: `/reports`, element: <Reports /> },
]);
const icon = { path: "./icon.svg" };
"""
JSX = """<Routes>
  <Route path="/settings" element={<Settings />} />
  <Route path={"/help"} element={<Help />} />
  <Route path="*" element={<NotFound />} />
  <Route path="/settings" element={<Settings />} />
</Routes>"""


def test_routes_from_source_reads_object_and_jsx_routes() -> None:
    assert routes_from_source(ROUTER) == ["/", "/orders", ":id", "/reports"]
    assert routes_from_source(JSX) == ["/settings", "/help", "*"]


def test_routes_from_source_skips_file_paths() -> None:
    text = 'const a = { path: "./x.js" }; b.path = "src/app.css"; c = { path: "https://x.io" };'
    assert routes_from_source(text) == []


def test_routes_in_project_reads_router_files_only(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "router.tsx").write_text(ROUTER)
    (tmp_path / "src" / "App.jsx").write_text(JSX)
    (tmp_path / "src" / "config.ts").write_text('export const cfg = { path: "/not-a-route" };')
    (tmp_path / "node_modules" / "lib").mkdir(parents=True)
    (tmp_path / "node_modules" / "lib" / "r.js").write_text('<Route path="/vendored" />')
    (tmp_path / "src" / "notes.md").write_text('<Route path="/docs" />')
    assert routes_in_project(tmp_path) == [
        "/settings",
        "/help",
        "*",
        "/",
        "/orders",
        ":id",
        "/reports",
    ]


def test_route_urls_follow_the_start_url_routing() -> None:
    paths = ["/", "/orders", "/orders/:id", "settings", "*", "/orders"]
    assert route_urls("http://127.0.0.1:5173/app", paths) == [
        "http://127.0.0.1:5173/",
        "http://127.0.0.1:5173/orders",
    ]
    assert route_urls("http://127.0.0.1:8077/#/products", ["/cart"]) == [
        "http://127.0.0.1:8077/#/cart"
    ]
    assert route_urls("http://h/#!/a", ["/b"]) == ["http://h/#!/b"]


def test_route_key_keeps_hash_routes_and_drops_anchors() -> None:
    assert route_key("http://h/docs#intro") == route_key("http://h/docs")
    assert route_key("http://h/#/cart") != route_key("http://h/#/orders")
    assert route_key("http://h") == "http://h/"
    assert route_key("http://h/p?q=1#!/x") == "http://h/p?q=1#!/x"


def test_dead_controls_come_from_no_effect_steps() -> None:
    steps: list[dict[str, Any]] = [
        {"action": 'click button "Clear cart"', "url": "http://h/#/cart", "no_effect": True},
        {"action": 'click button "Save"', "url": "http://h/", "no_effect": False},
        {"action": "snapshot", "url": "http://h/"},
        {"action": "click e4", "no_effect": True, "evidence": ["screenshots/001-x.png"]},
    ]
    found = dead_controls(steps)
    assert [f.message for f in found] == [
        'dead control: click button "Clear cart" on http://h/#/cart changed nothing',
        "dead control: click e4 changed nothing",
    ]
    assert all(f.status == "fail" and f.check == "ui" for f in found)
    assert found[1].evidence == ("screenshots/001-x.png",)


def test_framework_errors_take_page_errors_and_react_console_errors() -> None:
    steps: list[dict[str, Any]] = [
        {"action": "click e1", "page_errors": ["kaboom"], "console_errors": []},
        {"action": "click e2", "console_errors": ["Minified React error #31; visit ..."]},
        {"action": "click e3", "console_errors": ["Failed to load resource (network)"]},
    ]
    found = framework_errors(steps)
    assert [f.message for f in found] == [
        "page error after click e1: kaboom",
        "page error after click e2: Minified React error #31; visit ...",
    ]


def test_load_problem_names_the_failure() -> None:
    assert load_problem(Load(status=200)) is None
    assert load_problem(Load()) is None  # a same-document navigation has no response
    assert load_problem(Load(status=404)) == "returns HTTP 404"
    assert load_problem(Load(hops=11)) == "is a redirect loop (11 navigations)"
    too_many = Load(error="net::ERR_TOO_MANY_REDIRECTS at http://h/")
    assert load_problem(too_many) == "is a redirect loop (too many redirects)"
    assert load_problem(Load(error="net::ERR_CONNECTION_REFUSED")) == (
        "fails to load: net::ERR_CONNECTION_REFUSED"
    )


def test_screen_problem_spots_broken_screens() -> None:
    fine = {"title": "Shop", "heading": "Products", "blank": False, "media": False}
    assert screen_problem(fine) is None
    assert screen_problem({}) is None
    assert screen_problem({**fine, "overlay": True}) == "shows the framework's error overlay"
    assert screen_problem({**fine, "react": True}) == "shows a React error"
    assert screen_problem({**fine, "blank": True}) == "is blank"
    assert screen_problem({**fine, "blank": True, "media": True}) is None
    assert screen_problem({**fine, "heading": "Not found"}) == 'says "Not found"'
    assert screen_problem({**fine, "title": "404 | Shop"}) == 'says "404 | Shop"'


def test_findings_record_into_the_run(tmp_path: Path) -> None:
    run = RunStore(tmp_path).start("ui", "dev")
    record(run, dead_controls([{"action": "click e4", "no_effect": True}]))
    checks = json.loads((run.path / "checks.json").read_text())
    assert checks[0]["check"] == "ui: dead control: click e4 changed nothing"
    assert checks[0]["status"] == "fail"


# Live: the example shop and a small page server, in headless Playwright Chromium.


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def shop(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[str]:
    port = _free_port()
    env = {**os.environ, "VOICEQA_SHOP_BUG": getattr(request, "param", "")}
    proc = subprocess.Popen(
        [sys.executable, str(SHOP), "--port", str(port), "--db", str(tmp_path / "shop.db")],
        env=env,
        stdout=subprocess.DEVNULL,
    )
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), 0.1).close()
                break
            except OSError:
                if proc.poll() is not None:
                    pytest.fail("the shop did not start")
                threading.Event().wait(0.1)
        yield f"http://127.0.0.1:{port}"
    finally:
        proc.terminate()
        proc.wait(5)


@pytest.fixture
async def page() -> AsyncIterator[Any]:
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            yield await browser.new_page()
        finally:
            await browser.close()


@pytest.fixture
def run(tmp_path: Path) -> Run:
    (tmp_path / "project").mkdir()
    return RunStore(tmp_path / "project").start("ui", "dev")


def _fails(findings: list[Finding]) -> list[Finding]:
    return [f for f in findings if f.status == "fail"]


def _assert_screenshots(run: Run, finding: Finding) -> None:
    assert finding.evidence, finding.message
    for rel in finding.evidence:
        assert rel.startswith("screenshots/")
        assert (run.path / rel).read_bytes().startswith(b"\x89PNG")


async def _check(page: Any, url: str, run: Run, **options: Any) -> list[Finding]:
    from voiceqa.checks.ui import check_ui

    return await check_ui(page, f"{url}/#/products", run, limit=8, **options)


@pytest.mark.live
async def test_clean_shop_has_no_failures(shop: str, page: Any, run: Run) -> None:
    findings = await _check(page, shop, run, spinner_seconds=2)
    assert _fails(findings) == []
    assert len([f for f in findings if f.status == "pass"]) >= 8


@pytest.mark.live
@pytest.mark.parametrize("shop", ["dead-link"], indirect=True)
async def test_dead_link_is_reported_with_a_screenshot(shop: str, page: Any, run: Run) -> None:
    findings = await _check(page, shop, run, widths=(1280,), axe=False, spinner_seconds=1)
    dead = [f for f in _fails(findings) if f.message.startswith("dead link")]
    assert len(dead) == 1
    assert dead[0].message == (
        f'dead link "Help" on {shop}/#/products: {shop}/help returns HTTP 404'
    )
    _assert_screenshots(run, dead[0])
    assert len(_fails(findings)) == 1


@pytest.mark.live
@pytest.mark.parametrize("shop", ["stuck-spinner"], indirect=True)
async def test_stuck_spinner_is_reported_with_a_screenshot(shop: str, page: Any, run: Run) -> None:
    findings = await _check(page, shop, run, widths=(1280,), axe=False, spinner_seconds=1.5)
    stuck = _fails(findings)
    assert [f.message for f in stuck] == [
        f'spinner still showing after 1.5s on {shop}/#/summary: div#spinner "Loading..."'
    ]
    _assert_screenshots(run, stuck[0])


# Counts DOM changes and requests around a click, like the driver's no_effect.
_WATCH = """() => {
  window.__changes = 0;
  new MutationObserver(r => { window.__changes += r.length; })
    .observe(document, {subtree: true, childList: true, attributes: true, characterData: true});
}"""


async def _click_step(page: Any, name: str) -> dict[str, Any]:
    requests: list[str] = []
    page.on("request", lambda r: requests.append(r.url))
    await page.evaluate(_WATCH)
    url = page.url
    await page.get_by_role("button", name=name).click()
    await asyncio.sleep(1.0)
    changes = await page.evaluate("() => window.__changes")
    return {
        "action": f'click button "{name}"',
        "url": url,
        "no_effect": not requests and not changes and page.url == url,
        "page_errors": [],
        "console_errors": [],
    }


async def _cart_with_one_item(page: Any, shop: str) -> None:
    await page.goto(f"{shop}/#/products")
    await page.evaluate("() => localStorage.setItem('shop-cart', JSON.stringify({1: 2}))")
    await page.goto(f"{shop}/#/cart")
    await page.get_by_role("button", name="Clear cart").wait_for()


@pytest.mark.live
@pytest.mark.parametrize("shop", ["dead-button"], indirect=True)
async def test_dead_button_is_reported_with_a_screenshot(shop: str, page: Any, run: Run) -> None:
    from voiceqa.checks.ui import attach_screenshot

    await _cart_with_one_item(page, shop)
    found = dead_controls([await _click_step(page, "Clear cart")])
    assert [f.message for f in found] == [
        f'dead control: click button "Clear cart" on {shop}/#/cart changed nothing'
    ]
    shown = await attach_screenshot(page, run, found[0])
    _assert_screenshots(run, shown)
    record(run, [shown])
    checks = json.loads((run.path / "checks.json").read_text())
    assert checks[0]["evidence"] == list(shown.evidence)


@pytest.mark.live
async def test_working_clear_cart_is_not_a_dead_control(shop: str, page: Any) -> None:
    await _cart_with_one_item(page, shop)
    assert dead_controls([await _click_step(page, "Clear cart")]) == []


class NavHandler(BaseHTTPRequestHandler):
    """Pages that break navigation in the ways the route checks look for."""

    PAGES: ClassVar[dict[str, bytes]] = {
        "/": b"""<!doctype html><html lang="en"><title>Home</title><main><h1>Home</h1>
<a href="/deep">Deep</a> <a href="/sticky">Sticky</a> <a href="/crash">Crash</a>
<a href="#">Nowhere</a> <a href="/logout">Log out</a> <a href="/blank">Blank</a>
<a href="/noalt">No alt</a> <a href="/loop">Loop</a></main>""",
        "/loop": b"<!doctype html><title>Loop</title><h1>Loop</h1>"
        b"<script>setTimeout(() => location.reload(), 20)</script>",
        # Stands in for a deep link the server cannot serve: it works until you refresh.
        "/deep": b"<!doctype html><title>Deep</title><body><h1>Deep</h1>"
        b"<script>if (performance.getEntriesByType('navigation')[0].type === 'reload') "
        b"document.body.innerHTML = '';</script></body>",
        "/sticky": b"<!doctype html><title>Sticky</title><h1>Sticky</h1>"
        b"<script>history.pushState({}, '', location.href)</script>",
        "/crash": b"<!doctype html><title>Crash</title><h1>Crash</h1>"
        b"<script>console.error('Minified React error #31; visit https://react.dev'); "
        b"throw new Error('render failed')</script>",
        "/blank": b"<!doctype html><title>Blank</title><body></body>",
        "/noalt": b'<!doctype html><html lang="en"><title>No alt</title><main><h1>Img</h1>'
        b'<img src="/missing.png" width="10" height="10"></main>',
    }

    hits: ClassVar[list[str]] = []

    def do_GET(self) -> None:
        self.hits.append(self.path)
        body = self.PAGES.get(self.path.split("?")[0])
        self.send_response(200 if body is not None else 404)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body or b"<h1>404 Not Found</h1>")

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def nav_site() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), NavHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()


@pytest.mark.live
async def test_route_checks_catch_loops_refresh_back_errors_and_axe(
    nav_site: str, page: Any, run: Run
) -> None:
    from voiceqa.checks.ui import check_ui

    findings = await check_ui(page, f"{nav_site}/", run, widths=(1280,), spinner_seconds=0.5)
    by_status: dict[str, list[str]] = {}
    for f in findings:
        by_status.setdefault(f.status, []).append(f.message)
    fails = by_status["fail"]
    assert any(
        m.startswith(f'dead link "Loop" on {nav_site}/: {nav_site}/loop is a redirect loop')
        for m in fails
    ), fails
    assert f"refresh on {nav_site}/deep is blank" in fails
    assert f"Back from {nav_site}/sticky goes to {nav_site}/sticky" in fails
    crash = [f for f in findings if f.message.startswith(f"page error on {nav_site}/crash:")]
    assert crash
    assert "render failed" in crash[0].actual
    assert any("Minified React error" in e for e in crash[0].actual)
    assert f'dead link "Blank" on {nav_site}/: {nav_site}/blank is blank' in fails
    for f in _fails(findings):
        _assert_screenshots(run, f)
    warns = by_status["warn"]
    assert f'link "Nowhere" on {nav_site}/ goes nowhere' in warns
    assert any(
        m.startswith(f"accessibility: image-alt (critical) on {nav_site}/noalt") for m in warns
    ), warns
    assert "/logout" not in NavHandler.hits
