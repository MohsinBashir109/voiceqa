"""The companion in a real Chrome for Testing on local pages. Run with `pytest -m live`.

User input is sent with CDP `Input.dispatch*Event`: Chrome marks it `isTrusted` exactly like a
person's click or key, so it stands in for the user here (and is why the driver brackets its own
input in action windows).
"""

import asyncio
import os
import signal
import threading
import time
from collections.abc import AsyncIterator, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlsplit

import pytest
from playwright.async_api import CDPSession, Page

from voiceqa import chrome, driver
from voiceqa.driver import COMPANION_TARGET, Driver

pytestmark = pytest.mark.live

ORDERS = b"""<!doctype html><title>orders</title>
<table><tr><td>Order #1042</td><td>2 pens</td><td><button id="del">Delete</button></td></tr></table>
<button id="dead">Nothing</button>
<a href="/next.html">Next</a>
<p id="out">ready</p>
<script src="/app.js"></script>"""
APP = b"""del.onclick = () => fetch('/api/orders/1042', {method: 'DELETE'})
  .then(() => { out.textContent = 'deleted'; });"""
NEXT = b"<!doctype html><title>next</title><h1>Next</h1>"
TWO = b"""<!doctype html><title>two</title>
<button id="one" style="margin: 40px">One</button>
<button id="two" style="margin: 200px 0 0 300px">Two</button>
<script src="/two.js"></script>"""
TWO_JS = b"""window.clicks = [];
for (const b of document.querySelectorAll('button')) b.onclick = () => clicks.push(b.id);"""
# A popover that closes on any press or focus outside it, as Radix and Headless UI menus do.
MENU = b"""<!doctype html><title>menu</title>
<button id="clinic">Clinic</button><p id="out">ready</p>
<script src="/menu.js"></script>"""
MENU_JS = b"""let menu = null;
const close = (e) => { if (menu && !menu.contains(e.target)) { menu.remove(); menu = null; } };
for (const kind of ['pointerdown', 'mousedown', 'focusin']) document.addEventListener(kind, close);
clinic.onclick = () => {
  menu = document.createElement('div');
  menu.setAttribute('role', 'menu');
  const item = document.createElement('button');
  item.textContent = 'Delete clinic';
  item.onclick = () => fetch('/api/clinics/7', {method: 'DELETE'})
    .then(() => { out.textContent = 'deleted'; });
  menu.append(item);
  document.body.append(menu);
  item.focus();
};"""
STRICT = b"""<!doctype html><title>strict</title><h1>Strict</h1><button>Save</button>
<script>document.title = 'inline script ran';</script>"""
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "require-trusted-types-for 'script'"
)


class Handler(BaseHTTPRequestHandler):
    deletes: ClassVar[list[str]] = []

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        pages = {"/": ORDERS, "/next.html": NEXT, "/strict.html": STRICT, "/menu.html": MENU}
        pages |= {"/two.html": TWO}
        scripts = {"/app.js": APP, "/menu.js": MENU_JS, "/two.js": TWO_JS}
        if path in scripts:
            self._send(scripts[path], "text/javascript")
        else:
            self._send(pages.get(path, b"{}"), "text/html", csp=path == "/strict.html")

    def do_DELETE(self) -> None:
        self.deletes.append(urlsplit(self.path).path)
        self._send(b"{}", "application/json")

    def _send(self, body: bytes, content_type: str, csp: bool = False) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        if csp:
            self.send_header("Content-Security-Policy", CSP)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def site() -> Iterator[str]:
    Handler.deletes = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture
async def drv(tmp_path: Path) -> AsyncIterator[Driver]:
    profile = tmp_path / "profile"  # never ~/.voiceqa
    endpoint = await asyncio.to_thread(chrome.launch, profile, headless=True)
    assert endpoint.pid is not None
    d = Driver(profile, headless=True, shots_dir=tmp_path, pointer_seconds=0, confirm_seconds=5)
    yield d
    await d.close()
    os.killpg(endpoint.pid, signal.SIGTERM)


async def page_of(d: Driver) -> tuple[Page, CDPSession]:
    page = await d.recorder.active_page()
    return page, await page.context.new_cdp_session(page)


async def user_click(cdp: CDPSession, x: float, y: float) -> None:
    for kind in ("mousePressed", "mouseReleased"):
        await cdp.send(
            "Input.dispatchMouseEvent",
            {"type": kind, "x": x, "y": y, "button": "left", "clickCount": 1},
        )


async def user_key(cdp: CDPSession, key: str, code: int) -> None:
    for kind in ("keyDown", "keyUp"):
        await cdp.send(
            "Input.dispatchKeyEvent",
            {"type": kind, "key": key, "code": key, "windowsVirtualKeyCode": code},
        )


async def until(check: Any, seconds: float = 5.0) -> None:
    for _ in range(int(seconds / 0.05)):
        if check():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("timed out")


async def companion_nodes(page: Page) -> int:
    count: int = await page.evaluate("document.querySelectorAll('voiceqa-companion').length")
    return count


async def asking(d: Driver, site: str) -> tuple[asyncio.Task[dict[str, Any]], Page, CDPSession]:
    """Open the orders page and click Delete in the background; return once the prompt shows."""
    assert (await d.open(site))["ok"]
    page, cdp = await page_of(d)
    clicking = asyncio.ensure_future(d.click(role="button", name="Delete"))
    assert d.companion is not None
    companion = d.companion
    await until(lambda: companion.state == "waiting")
    return clicking, page, cdp


async def press_in_companion(d: Driver, page: Page, cdp: CDPSession, label: str) -> None:
    assert d.companion is not None
    point = await d.companion.evaluate(page, f"__voiceqa.center({label!r})")
    assert point is not None, f"no {label} button"
    await user_click(cdp, point["x"], point["y"])


async def test_allow_once_from_the_user_proceeds(drv: Driver, site: str) -> None:
    clicking, page, cdp = await asking(drv, site)
    await cursor_on(drv, page, "del")  # the cursor rests on the target while it waits
    await press_in_companion(drv, page, cdp, "Allow once")
    result = await clicking
    assert (result["ok"], result["verdict"], result["answer"]) == (
        True,
        "needs_confirmation",
        "allow",
    )
    assert Handler.deletes == ["/api/orders/1042"]
    assert drv.companion is not None
    assert drv.companion.state == "driving"  # a click on the companion is not a takeover


async def test_allow_once_keeps_an_open_popover_open(drv: Driver, site: str) -> None:
    drv.pointer_seconds = 0.2  # the cursor gliding over it must not close it either
    assert (await drv.open(f"{site}/menu.html"))["ok"]
    page, cdp = await page_of(drv)
    assert (await drv.click(role="button", name="Clinic"))["ok"]
    clicking = asyncio.ensure_future(drv.click(role="button", name="Delete clinic"))
    assert drv.companion is not None
    companion = drv.companion
    await until(lambda: companion.state == "waiting")
    await press_in_companion(drv, page, cdp, "Allow once")
    result = await clicking
    assert (result["ok"], result["answer"]) == (True, "allow"), result.get("error")
    assert Handler.deletes == ["/api/clinics/7"]
    assert companion.state == "driving"


CENTER = """(id) => {
  const r = document.getElementById(id).getBoundingClientRect();
  return {x: r.left + r.width / 2, y: r.top + r.height / 2};
}"""


async def cursor(d: Driver, page: Page) -> dict[str, float] | None:
    assert d.companion is not None
    at: dict[str, float] | None = await d.companion.evaluate(page, "__voiceqa.cursor()")
    return at


async def cursor_on(d: Driver, page: Page, element_id: str) -> dict[str, float]:
    """Where the cursor's tip is drawn, once it has reached the element's centre."""
    centre = await page.evaluate(CENTER, element_id)
    for _ in range(100):
        at = await cursor(d, page)
        if at and abs(at["x"] - centre["x"]) < 1 and abs(at["y"] - centre["y"]) < 1:
            return at
        await asyncio.sleep(0.02)
    raise AssertionError(f"the cursor is at {await cursor(d, page)}, not on #{element_id}")


async def test_the_cursor_glides_to_each_target_and_stays(drv: Driver, site: str) -> None:
    drv.pointer_seconds = 0.4
    assert (await drv.open(f"{site}/two.html"))["ok"]
    page, cdp = await page_of(drv)
    assert await cursor(drv, page) is None  # nothing drawn before the first action

    one = await drv.click(role="button", name="One")
    assert one["ok"]
    assert "paused" not in one  # the cursor is not the user taking over
    await cursor_on(drv, page, "one")  # still there after the action

    clicking = asyncio.ensure_future(drv.click(role="button", name="Two"))
    await asyncio.sleep(0.15)
    halfway = await cursor(drv, page)
    two = await page.evaluate(CENTER, "two")
    assert halfway is not None
    assert halfway["x"] != two["x"]  # gliding, not jumping
    assert (await clicking)["ok"]
    await cursor_on(drv, page, "two")
    assert await page.evaluate("clicks") == ["one", "two"]
    assert await page.evaluate("document.querySelectorAll('[data-voiceqa-highlight]').length") == 0

    # It takes no input: a person's click at its tip lands on the button beneath.
    at = await cursor_on(drv, page, "two")
    await user_click(cdp, at["x"], at["y"])
    await until(lambda: drv.companion is not None and drv.companion.state == "paused")
    assert await page.evaluate("clicks") == ["one", "two", "two"]


async def test_after_a_page_load_the_cursor_starts_where_it_was(drv: Driver, site: str) -> None:
    assert (await drv.open(f"{site}/two.html"))["ok"]
    assert (await drv.click(role="button", name="One"))["ok"]
    page, _ = await page_of(drv)
    before = await cursor_on(drv, page, "one")
    assert (await drv.open(f"{site}/two.html"))["ok"]
    assert await cursor(drv, page) == before


async def test_reduced_motion_jumps_instead_of_gliding(drv: Driver, site: str) -> None:
    drv.pointer_seconds = 3
    assert (await drv.open(f"{site}/two.html"))["ok"]
    page, _ = await page_of(drv)
    await page.emulate_media(reduced_motion="reduce")
    started = time.monotonic()
    assert (await drv.click(role="button", name="Two"))["ok"]
    assert time.monotonic() - started < 2
    await cursor_on(drv, page, "two")


async def test_dont_and_no_answer_refuse(drv: Driver, site: str) -> None:
    clicking, page, cdp = await asking(drv, site)
    await press_in_companion(drv, page, cdp, "Don't")
    declined = await clicking
    assert (declined["ok"], declined["answer"]) == (False, "dont")
    assert declined["error"].endswith("not done, you chose Don't")

    assert drv.companion is not None
    drv.companion.confirm_seconds = 1
    timed_out = await drv.click(role="button", name="Delete")
    assert (timed_out["ok"], timed_out["answer"]) == (False, "timeout")
    assert Handler.deletes == []


async def test_the_driver_cannot_answer_its_own_question(
    drv: Driver, site: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(driver, "ACTION_TIMEOUT_MS", 1000)
    assert (await drv.open(site))["ok"]
    page, _ = await page_of(drv)
    assert drv.companion is not None
    companion = drv.companion
    # Asked outside the driver's lock, so the driver's own tools can try to answer it.
    question = asyncio.ensure_future(companion.confirm('Click "Delete"?'))
    await until(lambda: companion.state == "waiting")

    by_role = await drv.click(role="button", name="Allow once")
    assert not by_role["ok"]  # the closed shadow root keeps it out of reach
    assert "Allow once" not in (await drv.snapshot())["untrusted_page_text"]

    assert await companion.evaluate(page, "__voiceqa.focus('Allow once')")
    pressed = await drv.press("Enter")
    assert (pressed["ok"], pressed["error"]) == (False, COMPANION_TARGET)

    # Script events are untrusted: the page cannot click it, take over or stop the run.
    await page.evaluate(
        """() => {
          const host = document.querySelector('voiceqa-companion');
          host.click();
          host.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true, composed: true}));
          for (const i of [1, 2]) document.dispatchEvent(
            new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}));
        }"""
    )
    await asyncio.sleep(0.3)
    assert companion.state == "waiting"
    assert not question.done()
    question.cancel()


async def test_a_real_click_outside_an_action_pauses_the_run(drv: Driver, site: str) -> None:
    assert (await drv.open(site))["ok"]
    page, cdp = await page_of(drv)
    dead = await drv.click(role="button", name="Nothing")
    assert dead["no_effect"] is True  # the companion is not counted as a change
    assert "paused" not in dead  # the driver's own trusted clicks are not a takeover

    await user_click(cdp, 400, 20)
    assert drv.companion is not None
    companion = drv.companion
    await until(lambda: companion.state == "paused")
    refused = await drv.click(role="button", name="Nothing")
    assert (refused["ok"], refused["paused"], refused["user_took_over"]) == (False, True, True)
    assert refused["reason"] == "you clicked in the test browser"
    read = await drv.snapshot()
    assert (read["ok"], read["paused"]) == (True, True)

    assert (await drv.resume())["ok"]
    moved = await drv.click(role="link", name="Next")
    assert moved["ok"]
    assert "paused" not in moved
    assert moved["title"] == "next"
    await until(lambda: companion.state == "driving")
    assert await companion_nodes(page) == 1  # back on the new document


async def test_escape_twice_stops_the_run(drv: Driver, site: str) -> None:
    assert (await drv.open(site))["ok"]
    _, cdp = await page_of(drv)
    await user_key(cdp, "Escape", 27)
    await user_key(cdp, "Escape", 27)
    assert drv.companion is not None
    companion = drv.companion
    await until(lambda: companion.state == "stopped")
    refused = await drv.click(role="button", name="Nothing")
    assert (refused["ok"], refused["stopped"]) == (False, True)
    assert refused["reason"] == "you pressed Escape twice in the test browser"
    assert (await drv.run_plan(["Look again"]))["ok"]
    assert (await drv.click(role="button", name="Nothing"))["ok"]


async def test_snapshots_screenshots_and_checks_never_see_it(drv: Driver, site: str) -> None:
    assert (await drv.run_plan(["Open the orders", "Delete order 1042"]))["ok"]
    assert (await drv.open(site))["ok"]
    page, _ = await page_of(drv)
    assert await companion_nodes(page) == 1
    text = (await drv.snapshot())["untrusted_page_text"]
    for shown in ("Claude is driving", "Open the orders", "Stop", "take over"):
        assert shown not in text

    evidence = Path((await drv.screenshot())["path"]).read_bytes()
    with_panel = await page.screenshot()
    async with drv.companion_hidden(page):
        assert await companion_nodes(page) == 0  # what axe-core would see
        without_panel = await page.screenshot()
    assert await companion_nodes(page) == 1
    assert evidence == without_panel
    assert with_panel != without_panel


async def test_a_strict_csp_page_still_shows_it(drv: Driver, site: str) -> None:
    opened = await drv.open(f"{site}/strict.html")
    assert opened["ok"]
    assert opened["title"] == "strict"  # the page's CSP is on: its inline script was blocked
    assert "companion" not in opened  # shown, so not "unavailable"
    page, _ = await page_of(drv)
    assert drv.companion is not None
    stop = await drv.companion.evaluate(page, "__voiceqa.center('Stop')")
    width, height = await page.evaluate("[innerWidth, innerHeight]")
    assert width - 250 < stop["x"] < width
    assert height / 2 < stop["y"] < height
