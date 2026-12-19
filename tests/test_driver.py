import asyncio
import itertools
import json
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest
from playwright.async_api import BrowserContext
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from voiceqa import chrome, driver
from voiceqa.capture import ConsoleEntry, NetworkCall, PageError
from voiceqa.driver import Driver
from voiceqa.redact import REDACTED

SNAPSHOT = """- generic [ref=e1]:
  - textbox "Name" [ref=e2]: ann
  - textbox "Password" [active] [ref=e3]: hunter22
  - combobox "Size" [ref=e4]:
    - option "Small" [selected]
  - button "Save" [ref=e5]
  - link "Reset" [ref=e6] [cursor=pointer]:
    - /url: /reset?token=abc
  - paragraph [ref=e7]: Bearer abcdefghijklmnop"""


@dataclass(eq=False)
class FakeLocator:
    page: "FakePage"
    target: str

    async def count(self) -> int:
        if self.page.count_fails:
            raise PlaywrightError("Invalid ref")
        return 1 if self.target in self.page.elements or "=" in self.target else 0

    async def scroll_into_view_if_needed(self, timeout: float) -> None:
        if self.page.highlight_fails:
            raise PlaywrightError("element is not visible")

    async def evaluate(self, expression: str, arg: Any = None, timeout: float = 0) -> Any:
        if "password" in expression:
            if self.target == "e2" and self.page.unreadable:
                raise PlaywrightError("detached")
            return self.target in self.page.passwords
        self.page.actions.append(("highlight", self.target, arg))
        return None

    async def click(self, timeout: float) -> None:
        self.page.actions.append(("click", self.target))
        self.page.effect()

    async def fill(self, text: str, timeout: float) -> None:
        self.page.actions.append(("fill", self.target, text))

    async def press(self, key: str, timeout: float) -> None:
        self.page.actions.append(("press", self.target, key))

    async def select_option(self, option: str, timeout: float) -> list[str]:
        return [option.lower()]

    def filter(self, visible: bool) -> "FakeLocator":
        return self

    @property
    def first(self) -> "FakeLocator":
        return self

    async def wait_for(self, timeout: float) -> None:
        if self.target not in self.page.text:
            raise PlaywrightTimeoutError(f"Locator.wait_for: Timeout {timeout:g}ms exceeded.")


@dataclass
class FakeKeyboard:
    pressed: list[str] = field(default_factory=list)

    async def press(self, key: str) -> None:
        self.pressed.append(key)


@dataclass(eq=False)
class FakePage:
    url: str = "http://127.0.0.1:8000/cart?token=abc"
    text: str = "Saved pen"
    snapshot_text: str = SNAPSHOT
    elements: set[str] = field(default_factory=lambda: {f"e{i}" for i in range(1, 8)})
    passwords: set[str] = field(default_factory=lambda: {"e3"})
    unreadable: bool = False
    highlight_fails: bool = False
    count_fails: bool = False
    closed: bool = False
    actions: list[tuple[Any, ...]] = field(default_factory=list)
    handlers: dict[str, list[Callable[[Any], None]]] = field(default_factory=dict)
    keyboard: FakeKeyboard = field(default_factory=FakeKeyboard)
    effect: Callable[[], None] = lambda: None

    async def title(self) -> str:
        return "Cart"

    async def evaluate(self, expression: str) -> str:
        return "visible"

    async def aria_snapshot(self, mode: str, timeout: float) -> str:
        return self.snapshot_text

    def get_by_ref(self, ref: str) -> FakeLocator:
        return FakeLocator(self, ref)

    def get_by_role(self, role: str, name: str | None, exact: bool) -> FakeLocator:
        return FakeLocator(self, f"role={role} name={name}")

    def get_by_text(self, text: str) -> FakeLocator:
        return FakeLocator(self, text)

    def on(self, event: str, handler: Callable[[Any], None]) -> None:
        self.handlers.setdefault(event, []).append(handler)

    def is_closed(self) -> bool:
        return self.closed

    async def goto(self, url: str, timeout: float) -> None:
        self.url = url
        for handler in self.handlers.get("domcontentloaded", []):
            handler(self)

    async def screenshot(self, path: Path) -> None:
        path.write_bytes(b"png")


@dataclass
class FakeBrowser:
    connected: bool = True

    def is_connected(self) -> bool:
        return self.connected


@dataclass
class FakeContext:
    pages: list[FakePage]
    browser: FakeBrowser = field(default_factory=FakeBrowser)

    async def new_page(self) -> FakePage:
        page = FakePage(url="about:blank")
        self.pages.append(page)
        return page


def attached(page: FakePage | None = None, **options: Any) -> tuple[Driver, FakePage]:
    page = page or FakePage()
    drv = Driver(highlight_seconds=0.001, quiet_seconds=0.01, **options)
    drv.recorder._context = cast(BrowserContext, FakeContext([page]))
    return drv, page


def api_call(path: str, **fields: Any) -> NetworkCall:
    url = f"http://127.0.0.1:8000{path}"
    return NetworkCall(0, time.time(), "GET", url, "fetch", 1, {}, finished=time.time(), **fields)


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "javascript:alert(1)",
        "chrome://settings",
        "data:text/html,x",
        "http://",
    ],
)
async def test_open_refuses_anything_but_web_urls(url: str) -> None:
    drv = Driver()
    result = await drv.open(url)
    assert not result["ok"]
    assert result["error"].startswith("only http and https URLs")
    assert drv.recorder.steps == []
    assert drv.recorder.context is None


async def test_a_click_reports_what_its_step_caused() -> None:
    drv, page = attached()
    drv.recorder.calls.append(api_call("/api/before"))

    def save() -> None:
        rec = drv.recorder
        rec.calls.append(
            api_call(
                "/api/items",
                status=201,
                request_body={"name": "pen", "password": REDACTED},
                response_body={"id": 7},
            )
        )
        rec.calls.append(
            NetworkCall(
                0, time.time(), "GET", "http://127.0.0.1/app.js", "script", 1, {}, finished=1.0
            )
        )
        rec.calls.append(api_call("/api/slow", failure="net::ERR_ABORTED"))
        rec.console.append(ConsoleEntry(time.time(), 1, "error", "save failed", "app.js:3"))
        rec.console.append(ConsoleEntry(time.time(), 1, "warning", "slow", "app.js:4"))
        rec.errors.append(PageError(time.time(), 1, "kaboom", ""))

    page.effect = save
    await drv.snapshot()
    result = await drv.click("e5")

    json.dumps(result)
    assert result == {
        "ok": True,
        "action": "click e5",
        "url": f"http://127.0.0.1:8000/cart?token={REDACTED}",
        "title": "Cart",
        "calls": [
            {
                "method": "GET",
                "url": "http://127.0.0.1:8000/api/items",
                "status": 201,
                "request_body": '{"name":"pen","password":"[REDACTED]"}',
                "response_body": '{"id":7}',
            },
            {
                "method": "GET",
                "url": "http://127.0.0.1:8000/api/slow",
                "status": None,
                "failure": "net::ERR_ABORTED",
            },
        ],
        "console_errors": ["save failed (app.js:3)"],
        "page_errors": ["kaboom"],
    }
    assert page.actions == [("highlight", "e5", 1), ("click", "e5")]
    steps = {c["url"]: c["step"] for c in drv.summary()["calls"]}
    assert steps["http://127.0.0.1:8000/api/before"] is None
    assert steps["http://127.0.0.1:8000/api/items"] == "click e5"


async def test_long_bodies_and_many_calls_are_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(driver, "MAX_CALLS", 1)
    drv, page = attached()
    body = {"items": ["x" * 50] * 20}
    page.effect = lambda: drv.recorder.calls.extend(
        [api_call("/api/a", response_body=body), api_call("/api/b")]
    )
    result = await drv.click(role="button", name="Save")
    [shown] = result["calls"]
    assert len(shown["response_body"]) == driver.PREVIEW_CHARS + 3
    assert shown["response_body"].endswith("...")
    assert result["calls_not_shown"] == 1
    assert result["action"] == "click button 'Save'"
    assert page.actions[-1] == ("click", "role=button name=Save")


async def test_snapshot_hides_passwords_and_secrets() -> None:
    drv, _ = attached()
    result = await drv.snapshot()
    assert result["ok"]
    assert not result["truncated"]
    text = result["snapshot"]
    assert 'textbox "Name" [ref=e2]: ann' in text
    assert f'textbox "Password" [active] [ref=e3]: {REDACTED}' in text
    assert "hunter22" not in text
    assert f"/url: /reset?token={REDACTED}" in text
    assert f"paragraph [ref=e7]: Bearer {REDACTED}" in text


async def test_a_textbox_that_cannot_be_checked_is_hidden() -> None:
    drv, page = attached()
    page.unreadable = True
    text = (await drv.snapshot())["snapshot"]
    assert f'textbox "Name" [ref=e2]: {REDACTED}' in text


async def test_a_long_snapshot_is_cut_at_a_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(driver, "MAX_SNAPSHOT_CHARS", 60)
    drv, _ = attached()
    result = await drv.snapshot()
    assert result["truncated"]
    assert result["snapshot"] == '- generic [ref=e1]:\n  - textbox "Name" [ref=e2]: ann'

    monkeypatch.setattr(driver, "MAX_SNAPSHOT_CHARS", 5)
    assert (await drv.snapshot())["snapshot"] == "- gen"


@pytest.mark.parametrize(
    ("setup", "ref"),
    [
        (lambda page: None, "e99"),  # not in the last snapshot
        (lambda page: page.elements.discard("e5"), "e5"),  # removed from the page
        (lambda page: setattr(page, "closed", True), "e5"),
        (lambda page: setattr(page, "count_fails", True), "e5"),
    ],
)
async def test_stale_refs_ask_for_a_new_snapshot(
    setup: Callable[[FakePage], object], ref: str
) -> None:
    drv, page = attached()
    await drv.snapshot()
    setup(page)
    result = await drv.click(ref)
    assert not result["ok"]
    assert "take a new snapshot" in result["error"]
    assert ("click", ref) not in page.actions


async def test_refs_need_a_snapshot_and_end_with_the_document() -> None:
    drv, page = attached()
    assert "stale" in (await drv.type("e2", "pen"))["error"]

    await drv.snapshot()
    assert (await drv.type("e2", "pen"))["ok"]
    await page.goto("http://127.0.0.1:8000/next", timeout=1)  # the click led to a new page
    assert "stale" in (await drv.click("e5"))["error"]

    await drv.snapshot()
    assert (await drv.open("http://127.0.0.1:8000/"))["ok"]
    assert "stale" in (await drv.click("e5"))["error"]
    assert "not an element ref" in (await drv.click("Save"))["error"]


async def test_click_needs_a_ref_or_a_role() -> None:
    drv, _ = attached()
    result = await drv.click()
    assert not result["ok"]
    assert drv.recorder.steps == []


async def test_type_select_press_and_screenshot(tmp_path: Path) -> None:
    drv, page = attached(shots_dir=tmp_path)
    await drv.snapshot()

    typed = await drv.type("e3", "hunter22", submit=True)
    assert typed["action"] == "type e3 and submit"
    assert ("fill", "e3", "hunter22") in page.actions
    assert page.actions[-1] == ("press", "e3", "Enter")

    assert (await drv.select("e4", "Large"))["selected"] == ["large"]
    assert (await drv.press("Escape"))["action"] == "press Escape"
    assert page.keyboard.pressed == ["Escape"]

    shot = await drv.screenshot()
    assert Path(shot["path"]).read_bytes() == b"png"
    assert Path(shot["path"]).parent == tmp_path
    assert "hunter22" not in json.dumps(drv.summary())


async def test_screenshots_go_to_a_temporary_folder_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(tempfile, "mkdtemp", lambda prefix: str(tmp_path))
    drv, _ = attached()
    shot = await drv.screenshot()
    assert Path(shot["path"]) == tmp_path / "step-1.png"


async def test_a_highlight_that_fails_does_not_block_the_action() -> None:
    drv, page = attached()
    page.highlight_fails = True
    await drv.snapshot()
    assert (await drv.click("e5"))["ok"]
    assert page.actions == [("click", "e5")]


async def test_wait_for_text_network_or_time() -> None:
    drv, _ = attached()
    assert (await drv.wait_for("Saved pen"))["action"] == "wait for text 'Saved pen'"
    missing = await drv.wait_for("Gone", timeout=0)
    assert not missing["ok"]
    assert "Timeout 1ms" in missing["error"]

    assert (await drv.wait_for(network_idle=True, timeout=1))["ok"]
    drv.recorder.calls.append(NetworkCall(0, time.time(), "GET", "/api/poll", "fetch", 1, {}))
    busy = await drv.wait_for(network_idle=True, timeout=0.05)
    assert busy["error"] == "the network was still busy after 0.05s"

    paused = await drv.wait_for(timeout=0.01)
    assert (paused["ok"], paused["action"]) == (True, "wait 0.01s")


async def test_playwright_errors_come_back_short_and_redacted() -> None:
    drv, page = attached()

    def fail() -> None:
        raise PlaywrightError("Bearer abcdefghijklmnop " + "x" * 2000)

    page.effect = fail
    await drv.snapshot()
    result = await drv.click("e5")
    assert not result["ok"]
    assert result["error"].startswith(f"Bearer {REDACTED} x")
    assert len(result["error"]) == driver.MAX_ERROR_CHARS + 3
    assert drv.recorder.steps[-1].end is not None


async def test_steps_never_overlap() -> None:
    drv, _ = attached()
    await asyncio.gather(drv.press("a"), drv.press("b"), drv.wait_for(timeout=0.02))
    steps = drv.recorder.steps
    assert len(steps) == 3
    for before, after in itertools.pairwise(steps):
        assert before.end is not None
        assert before.end <= after.start


async def test_the_browser_is_started_and_restarted(monkeypatch: pytest.MonkeyPatch) -> None:
    drv = Driver(highlight_seconds=0, quiet_seconds=0.01)
    contexts = [FakeContext([]), FakeContext([FakePage()])]
    started: list[Path] = []
    closed: list[bool] = []

    def ensure_running(profile: Path, *, headless: bool) -> chrome.Endpoint:
        started.append(profile)
        return chrome.Endpoint("http://127.0.0.1:9", "ws://127.0.0.1:9/x", "Chrome")

    async def attach(endpoint: str) -> None:
        drv.recorder._context = cast(BrowserContext, contexts.pop(0))

    async def close() -> None:
        closed.append(True)

    monkeypatch.setattr(chrome, "ensure_running", ensure_running)
    monkeypatch.setattr(drv.recorder, "attach", attach)
    monkeypatch.setattr(drv.recorder, "close", close)

    opened = await drv.open("http://127.0.0.1:8000/")
    assert opened["ok"]
    assert opened["url"] == "http://127.0.0.1:8000/"  # a tab was opened for it
    assert drv.endpoint is not None

    first = cast(FakeContext, drv.recorder.context)
    first.browser.connected = False  # the person closed the browser
    assert (await drv.press("Enter"))["ok"]
    assert started == [chrome.PROFILE_DIR, chrome.PROFILE_DIR]
    assert closed == [True]


async def test_a_browser_that_will_not_start_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def ensure_running(profile: Path, *, headless: bool) -> chrome.Endpoint:
        raise chrome.ChromeError("Chrome for Testing is not installed: playwright install chromium")

    monkeypatch.setattr(chrome, "ensure_running", ensure_running)
    result = await Driver().snapshot()
    assert result["ok"] is False
    assert result["url"] is None
    assert result["error"].startswith("Chrome for Testing is not installed")


async def test_close_detaches_the_recorder() -> None:
    drv = Driver()
    await drv.close()
    assert drv.recorder.context is None
