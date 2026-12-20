import asyncio
import contextlib
import itertools
import json
import tempfile
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest
from playwright.async_api import BrowserContext, Page
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from voiceqa import chrome, driver
from voiceqa.capture import ConsoleEntry, NetworkCall, PageError
from voiceqa.companion import BINDING, Answer, Companion, _Tab
from voiceqa.driver import Driver
from voiceqa.gate import NO_COMPANION, Policy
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


NO_CONTEXT: dict[str, Any] = {"name": "", "field": False, "submit": None, "dialog": None}


@dataclass(eq=False)
class FakeLocator:
    page: "FakePage"
    target: str

    async def count(self) -> int:
        if self.page.count_fails:
            raise PlaywrightError("Invalid ref")
        return 1 if self.target in self.page.elements or "=" in self.target else 0

    async def scroll_into_view_if_needed(self, timeout: float) -> None:
        if self.page.point_fails:
            raise PlaywrightError("element is not visible")

    async def evaluate(self, expression: str, arg: Any = None, timeout: float = 0) -> Any:
        if "closest('form')" in expression:
            return {**NO_CONTEXT, **self.page.contexts.get(self.target, {})}
        if "password" in expression:
            if self.target == "e2" and self.page.unreadable:
                raise PlaywrightError("detached")
            return self.target in self.page.passwords
        return None

    async def bounding_box(self, timeout: float) -> dict[str, float]:
        self.page.actions.append(("point", self.target))
        return {"x": 10, "y": 20, "width": 30, "height": 40}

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
    point_fails: bool = False
    count_fails: bool = False
    closed: bool = False
    actions: list[tuple[Any, ...]] = field(default_factory=list)
    handlers: dict[str, list[Callable[[Any], None]]] = field(default_factory=dict)
    keyboard: FakeKeyboard = field(default_factory=FakeKeyboard)
    effect: Callable[[], object] = lambda: None
    contexts: dict[str, dict[str, Any]] = field(default_factory=dict)
    focused: dict[str, Any] | None = None
    changes: int | None = 0
    watching: bool = False
    masks: list[str] = field(default_factory=list)
    context: "FakeContext | None" = None

    async def title(self) -> str:
        return "Cart"

    async def evaluate(self, expression: str) -> Any:
        if "__voiceqaWatch" in expression:
            if "delete window" in expression:
                return self.changes
            self.watching, self.changes = True, 0
            return None
        if "activeElement" in expression:
            return self.focused and {**NO_CONTEXT, **self.focused}
        return "visible"

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)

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

    async def screenshot(self, path: Path, mask: list[FakeLocator]) -> None:
        self.masks = [m.target for m in mask]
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
    routes: list[Callable[[Any], Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        for page in self.pages:
            page.context = self

    async def new_page(self) -> FakePage:
        page = FakePage(url="about:blank", context=self)
        self.pages.append(page)
        return page

    async def route(self, url: str, handler: Callable[[Any], Any]) -> None:
        self.routes.append(handler)

    def on(self, event: str, handler: Callable[[Any], Any]) -> None:
        pass

    async def new_cdp_session(self, page: FakePage) -> None:
        raise PlaywrightError("no CDP in a fake browser")


@pytest.fixture(autouse=True)
def private_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # Never lock or touch the real ~/.voiceqa/browser-profile from a test.
    monkeypatch.setattr(chrome, "PROFILE_DIR", tmp_path / "profile")
    return tmp_path / "profile"


def attached(page: FakePage | None = None, **options: Any) -> tuple[Driver, FakePage]:
    page = page or FakePage()
    options.setdefault("companion", False)
    drv = Driver(pointer_seconds=0.001, quiet_seconds=0.01, **options)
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
        "verdict": "allow",
        "no_effect": False,
    }
    assert page.actions == [("click", "e5")]  # no companion, so no cursor to move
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
    text = result["untrusted_page_text"]
    assert 'textbox "Name" [ref=e2]: ann' in text
    assert f'textbox "Password" [active] [ref=e3]: {REDACTED}' in text
    assert "hunter22" not in text
    assert f"/url: /reset?token={REDACTED}" in text
    assert f"paragraph [ref=e7]: Bearer {REDACTED}" in text


async def test_a_textbox_that_cannot_be_checked_is_hidden() -> None:
    drv, page = attached()
    page.unreadable = True
    text = (await drv.snapshot())["untrusted_page_text"]
    assert f'textbox "Name" [ref=e2]: {REDACTED}' in text


async def test_a_long_snapshot_is_cut_at_a_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(driver, "MAX_SNAPSHOT_CHARS", 60)
    drv, _ = attached()
    result = await drv.snapshot()
    assert result["truncated"]
    assert result["untrusted_page_text"] == '- generic [ref=e1]:\n  - textbox "Name" [ref=e2]: ann'

    monkeypatch.setattr(driver, "MAX_SNAPSHOT_CHARS", 5)
    assert (await drv.snapshot())["untrusted_page_text"] == "- gen"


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
    assert page.masks == ["input[type=password]"]
    assert "hunter22" not in json.dumps(drv.summary())


async def test_screenshots_go_to_a_temporary_folder_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(tempfile, "mkdtemp", lambda prefix: str(tmp_path))
    drv, _ = attached()
    shot = await drv.screenshot()
    assert Path(shot["path"]) == tmp_path / "step-1.png"


async def test_a_cursor_that_cannot_reach_the_target_does_not_block_the_action() -> None:
    drv, page = attached()
    drv.companion = FakeCompanion()
    page.point_fails = True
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
    drv = Driver(pointer_seconds=0, quiet_seconds=0.01)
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


GATED = """- dialog [ref=e1]:
  - paragraph [ref=e2]: Delete report 12?
  - button "Delete" [ref=e3]
  - button "Cancel" [ref=e4]
  - button "OK" [ref=e5]
  - combobox "Bulk action" [ref=e6]
  - textbox "Message" [ref=e7]"""
IN_DIALOG = {"dialog": "Delete report 12?"}


def gated(**options: Any) -> tuple[Driver, FakePage]:
    page = FakePage(snapshot_text=GATED)
    page.contexts = dict.fromkeys(("e3", "e4", "e5", "e6"), IN_DIALOG)
    page.contexts["e7"] = {"field": True, "submit": "Send", "name": "Message"}
    return attached(page, **options)


async def test_a_destructive_click_is_refused_without_the_companion() -> None:
    drv, page = gated()
    await drv.snapshot()
    result = await drv.click("e3")
    assert (result["ok"], result["verdict"]) == (False, "deny")
    assert result["error"] == f'button "Delete" reads as "Delete": {NO_COMPANION}'
    assert "no_effect" not in result
    assert page.actions == []  # never clicked

    ok = await drv.click("e5")  # a plain name inside a risky dialog
    assert "(the dialog it is in)" in ok["error"]

    cancel = await drv.click("e4")
    assert (cancel["ok"], cancel["verdict"]) == (True, "allow")
    assert page.actions[-1] == ("click", "e4")


async def test_observe_refuses_and_confirm_false_allows() -> None:
    drv, page = gated(policy=Policy(writes="observe", confirm=False))
    await drv.snapshot()
    assert 'writes = "observe" refuses it' in (await drv.click("e3"))["error"]
    await drv.close()

    drv, page = gated(policy=Policy(confirm=False))
    await drv.snapshot()
    assert (await drv.click("e3"))["verdict"] == "allow"
    assert page.actions[-1] == ("click", "e3")


async def test_a_click_by_role_is_gated_by_its_name() -> None:
    drv, _ = attached()
    result = await drv.click(role="button", name="Remove item")
    assert result["verdict"] == "deny"
    assert result["error"].startswith('button "Remove item" reads as "Remove"')


async def test_a_nameless_target_is_judged_by_its_text() -> None:
    drv, page = attached(FakePage(snapshot_text="- generic [ref=e1]: Delete account"))
    page.contexts["e1"] = {"name": "Delete account"}
    await drv.snapshot()
    assert (await drv.click("e1"))["verdict"] == "deny"


async def test_dry_run_points_and_acts_on_nothing() -> None:
    drv, page, _ = with_companion()
    await drv.snapshot()
    would = await drv.click("e4", dry_run=True)
    assert would["ok"]
    assert (would["dry_run"], would["would_do"], would["verdict"]) == (
        True,
        'click button "Cancel"',
        "allow",
    )
    ask = await drv.click("e3", dry_run=True)
    assert (ask["ok"], ask["verdict"]) == (True, "needs_confirmation")
    assert ask["would_ask"] == 'button "Delete" reads as "Delete"'
    typed = await drv.type("e7", "hi", dry_run=True)
    assert typed["would_do"] == 'type into textbox "Message"'
    assert "no_effect" not in typed
    assert [a[0] for a in page.actions] == ["point"] * 3
    await drv.close()

    drv, page = gated(policy=Policy(writes="observe", dry_run=True))
    await drv.snapshot()
    denied = await drv.click("e3")
    assert (denied["ok"], denied["verdict"], denied["dry_run"]) == (False, "deny", True)
    assert ("click", "e4") not in page.actions
    assert (await drv.press("Enter"))["would_do"] == "press key Enter"
    assert page.keyboard.pressed == []


async def test_arguments_cannot_widen_the_policy() -> None:
    drv, page = gated(policy=Policy(writes="observe"))
    await drv.snapshot()
    steps = len(drv.recorder.steps)
    for call in (
        drv.click("e4", writes="allow"),
        drv.type("e7", "hi", writes="test-accounts"),
        drv.select("e6", "x", writes="allow"),
        drv.press("Enter", writes="bogus"),
    ):
        result = await call
        assert not result["ok"]
        assert "looser" in result["error"] or "must be one of" in result["error"]
    assert len(drv.recorder.steps) == steps  # refused before anything ran
    assert page.actions == []


async def test_a_call_can_narrow_to_observe_and_block_writes() -> None:
    drv, page = gated(policy=Policy(origins=frozenset({"http://127.0.0.1:8000"})))
    await drv.snapshot()
    context = cast(FakeContext, drv.recorder.context)
    assert context.routes == []
    assert (await drv.click("e3", writes="observe"))["error"].endswith('"observe" refuses it')
    [handler] = context.routes

    post = FakeRoute("POST", "http://127.0.0.1:8000/graphql?token=abc")

    def send_post() -> None:
        drv.recorder._spawn(handler(post))

    page.effect = send_post
    result = await drv.click("e4", writes="observe")
    assert post.outcome == "abort blockedbyclient"
    assert result["blocked_requests"] == [
        {"method": "POST", "url": f"http://127.0.0.1:8000/graphql?token={REDACTED}"}
    ]
    assert result["no_effect"] is False

    # Back on the environment's own policy the same request goes through.
    again = FakeRoute("POST", "http://127.0.0.1:8000/graphql")
    await handler(again)
    assert again.outcome == "fallback"
    get = FakeRoute("GET", "http://127.0.0.1:8000/api")
    drv._active = Policy(writes="observe")
    await handler(get)
    assert get.outcome == "fallback"
    await handler(FakeRoute("POST", "http://127.0.0.1:8000/x", fails=True))  # tab gone: ignored


async def test_observe_from_the_start_guards_every_request() -> None:
    drv, _ = attached(policy=Policy(writes="observe"))
    await drv.snapshot()
    await drv.press("Tab")
    assert len(cast(FakeContext, drv.recorder.context).routes) == 1


async def test_submitting_is_gated_like_the_form_submit_button() -> None:
    drv, page = gated()
    await drv.snapshot()
    sent = await drv.type("e7", "hi", submit=True)
    assert sent["verdict"] == "deny"
    assert sent["error"].startswith('textbox "Message", submitting with button "Send" reads as')
    assert not any(a[0] in ("fill", "press") for a in page.actions)

    typed = await drv.type("e7", "hi")
    assert (typed["ok"], typed["verdict"]) == (True, "allow")
    assert page.actions[-1] == ("fill", "e7", "hi")

    page.contexts["e7"] = {"field": True, "name": "Search"}
    assert (await drv.type("e7", "pens", submit=True))["ok"]


@pytest.mark.parametrize(
    ("focused", "key", "verdict"),
    [
        (None, "Delete", "deny"),  # nothing focused: Delete may act on a selection
        (None, "Enter", "allow"),
        ({"field": True, "name": "Notes"}, "Delete", "allow"),  # editing text
        ({"field": True, "submit": "Pay now"}, "Enter", "deny"),
        ({"field": True, "submit": "Save"}, "Control+Enter", "allow"),
        ({"name": "Remove item"}, "Enter", "deny"),
        ({"name": "Remove item"}, " ", "deny"),
        ({"name": "Remove item"}, "Tab", "allow"),
        ({"name": "Cancel", "dialog": "Delete report 12?"}, "Enter", "allow"),
    ],
)
async def test_keys_are_gated_by_what_they_activate(
    focused: dict[str, Any] | None, key: str, verdict: str
) -> None:
    drv, page = attached()
    page.focused = focused
    result = await drv.press(key)
    assert result["verdict"] == verdict
    assert page.keyboard.pressed == ([key] if verdict == "allow" else [])


async def test_select_is_gated_by_the_option() -> None:
    drv, page = gated()
    await drv.snapshot()
    page.contexts["e6"] = {}
    denied = await drv.select("e6", "Delete selected")
    assert denied["verdict"] == "deny"
    assert "selected" not in denied
    chosen = await drv.select("e6", "Archive")
    assert (chosen["ok"], chosen["selected"]) == (True, ["archive"])
    assert (await drv.select("e6", "Delete selected", dry_run=True))["would_ask"]


async def test_a_ref_whose_role_or_name_changed_is_stale() -> None:
    drv, page = attached()
    await drv.snapshot()
    page.snapshot_text = SNAPSHOT.replace('button "Save"', 'button "Delete"')
    result = await drv.click("e5")
    assert result["error"] == (
        'ref e5 is stale: it was button "Save" and is now button "Delete", take a new snapshot'
    )
    page.snapshot_text = SNAPSHOT.replace('  - button "Save" [ref=e5]\n', "")
    assert "stale" in (await drv.click("e5"))["error"]
    assert not any(a[0] == "click" for a in page.actions)


def test_snapshot_elements_keep_quoted_names() -> None:
    elements = driver._elements('- button "Say \\"hi\\"" [ref=e9]\n- generic [ref=f1e2]: x')
    assert elements == {"e9": ("button", 'Say "hi"'), "f1e2": ("generic", "")}


@pytest.mark.parametrize(
    ("effect", "no_effect"),
    [
        (lambda page: None, True),  # a dead button
        (lambda page: setattr(page, "changes", 2), False),  # the DOM changed
        (lambda page: setattr(page, "changes", None), False),  # a new document
        (lambda page: setattr(page, "url", "http://127.0.0.1:8000/next"), False),
        (lambda page: page.context.pages.append(FakePage()), False),  # a new tab
    ],
)
async def test_no_effect_says_whether_anything_happened(
    effect: Callable[[FakePage], object], no_effect: bool
) -> None:
    drv, page = attached()
    await drv.snapshot()
    page.effect = lambda: effect(page)
    result = await drv.click("e5")
    assert result["no_effect"] is no_effect
    assert page.watching


async def test_no_effect_is_left_out_when_it_cannot_be_told() -> None:
    drv, page = attached()
    await drv.snapshot()

    async def broken(expression: str) -> Any:
        raise PlaywrightError("Execution context was destroyed")

    page.evaluate = broken  # type: ignore[method-assign]
    result = await drv.click("e5")
    assert result["ok"]
    assert "no_effect" not in result


async def test_one_driver_acts_on_a_profile_at_a_time(private_profile: Path) -> None:
    first, _ = attached()
    second, _ = attached()
    assert (await first.snapshot())["ok"]

    refused = await second.snapshot()
    assert not refused["ok"]
    assert refused["error"].startswith("another voiceqa session is driving the test browser")
    assert (private_profile / driver.LOCK_FILE).exists()

    await first.close()
    assert (await second.snapshot())["ok"]
    await second.close()
    await second.close()  # closing twice is harmless


@dataclass
class FakeRequest:
    method: str
    url: str


class FakeRoute:
    def __init__(self, method: str, url: str, fails: bool = False) -> None:
        self.request = FakeRequest(method, url)
        self.fails = fails
        self.outcome: str | None = None

    async def abort(self, reason: str) -> None:
        if self.fails:
            raise PlaywrightError("Target page, context or browser has been closed")
        self.outcome = f"abort {reason}"

    async def fallback(self) -> None:
        self.outcome = "fallback"


class FakeCompanion(Companion):
    """The real state machine; the page side is faked: it shows, and answers with `answer`."""

    def __init__(self, shown: bool = True, answer: Answer = "allow") -> None:
        super().__init__(confirm_seconds=0.05)
        self.shown, self.answer = shown, answer
        self.asked: list[str] = []
        self.hidden_for: list[str] = []
        self.pointed: list[tuple[float, float]] = []

    async def point(self, page: Page, x: float, y: float, seconds: float) -> float:
        self.pointed.append((x, y))
        return 0.0

    async def attach(self, context: BrowserContext) -> None:
        pass

    async def show(self, page: Page) -> bool:
        return self.shown

    async def confirm(self, words: str) -> Answer:
        self.asked.append(words)
        return self.answer

    @contextlib.asynccontextmanager
    async def hidden(self, page: Page) -> AsyncIterator[None]:
        self.hidden_for.append("shot")
        yield


def with_companion(
    where: str | None = None, **options: Any
) -> tuple[Driver, FakePage, FakeCompanion]:
    drv, page = gated()
    page.contexts["e3"] = {**IN_DIALOG, "where": where}
    fake = FakeCompanion(**options)
    drv.companion = fake
    return drv, page, fake


def user(companion: Companion, kind: str, **fields: Any) -> None:
    event = {"type": kind, "token": companion.token, **fields}
    companion._on_message(_Tab(), {"name": BINDING, "payload": json.dumps(event)})


async def test_allow_once_in_the_companion_lets_a_destructive_click_through() -> None:
    drv, page, fake = with_companion("Order #1042")
    await drv.snapshot()
    windows: list[bool] = []
    page.effect = lambda: windows.append(fake.window)
    result = await drv.click("e3")
    assert (result["ok"], result["verdict"], result["answer"]) == (
        True,
        "needs_confirmation",
        "allow",
    )
    assert fake.asked == ['Click "Delete" on Order #1042?']
    assert page.actions == [("point", "e3"), ("click", "e3")]
    assert fake.pointed == [(25.0, 40.0)]  # the cursor went to the target's centre first
    assert windows == [True]  # the click ran inside an action window
    assert fake.window is False
    assert "companion" not in result


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        ("dont", "you chose Don't"),
        ("timeout", "no answer in time"),
        ("escape", "you pressed Escape"),
        ("stop", "you stopped the run"),
        ("takeover", "you took over"),
    ],
)
async def test_any_other_answer_refuses(answer: Answer, said: str) -> None:
    drv, page, _ = with_companion(answer=answer)
    await drv.snapshot()
    result = await drv.click("e3")
    assert (result["ok"], result["verdict"], result["answer"]) == (
        False,
        "needs_confirmation",
        answer,
    )
    assert result["error"] == f'button "Delete" reads as "Delete": not done, {said}'
    assert not any(a[0] == "click" for a in page.actions)


async def test_a_companion_that_cannot_show_means_no() -> None:
    drv, _, fake = with_companion(shown=False)
    await drv.snapshot()
    result = await drv.click("e3")
    assert (result["verdict"], result["companion"]) == ("deny", "unavailable")
    assert result["error"] == f'button "Delete" reads as "Delete": {NO_COMPANION}'
    assert fake.asked == []


async def test_typing_and_keys_ask_in_words() -> None:
    drv, page, fake = with_companion()
    await drv.snapshot()
    assert (await drv.type("e7", "hi", submit=True))["answer"] == "allow"
    page.focused = {"name": "Remove item"}
    assert (await drv.press("Enter"))["ok"]
    page.contexts["e6"] = {}
    assert (await drv.select("e6", "Delete selected"))["ok"]
    assert fake.asked == [
        'Submit "Send"?',
        'Press Enter on "Remove item"?',
        'Choose "Delete selected"?',
    ]


async def test_the_driver_never_acts_on_the_companion() -> None:
    drv, page, _ = with_companion()
    await drv.snapshot()
    page.contexts["e5"] = {"companion": True}
    clicked = await drv.click("e5")
    assert (clicked["ok"], clicked["error"]) == (False, driver.COMPANION_TARGET)
    page.focused = {"name": "Allow once", "companion": True}
    pressed = await drv.press("Enter")
    assert pressed["error"] == driver.COMPANION_TARGET
    assert page.keyboard.pressed == []
    assert not any(a[0] == "click" for a in page.actions)


async def test_a_takeover_pauses_actions_but_not_reading() -> None:
    drv, page, fake = with_companion()
    await drv.snapshot()
    user(fake, "takeover", how="click")
    flags = {"paused": True, "user_took_over": True, "reason": "you clicked in the test browser"}
    steps = len(drv.recorder.steps)
    for call in (
        drv.click("e4"),
        drv.type("e7", "x"),
        drv.select("e6", "a"),
        drv.press("Tab"),
        drv.open("http://127.0.0.1:8000/"),
    ):
        refused = await call
        assert not refused["ok"]
        assert refused["error"].startswith("paused: you clicked in the test browser.")
        assert refused.items() >= flags.items()
    assert len(drv.recorder.steps) == steps  # refused before anything ran
    assert page.actions == []

    read = await drv.snapshot()
    assert read["ok"]
    assert read.items() >= flags.items()
    assert (await drv.resume()) == {"ok": True}
    assert (await drv.click("e4"))["ok"]


async def test_a_takeover_while_the_target_is_shown_stops_the_action() -> None:
    drv, page, fake = with_companion()
    await drv.snapshot()

    async def grabbed(target: Any) -> None:
        user(fake, "takeover", how="key")

    drv._point = grabbed  # type: ignore[method-assign]
    result = await drv.click("e4")
    assert (result["ok"], result["paused"]) == (False, True)
    assert result["error"].startswith("paused: you typed in the test browser.")
    assert not any(a[0] == "click" for a in page.actions)


async def test_a_stopped_run_refuses_until_a_new_plan() -> None:
    drv, _, fake = with_companion()
    user(fake, "stop", how="escape")
    stopped = await drv.press("Tab")
    assert stopped["stopped"] is True
    assert "the run was stopped: you pressed Escape twice" in stopped["error"]
    resumed = await drv.resume()
    assert (resumed["ok"], resumed["stopped"]) == (False, True)

    planned = await drv.run_plan(["Open the shop", "Delete the order"])
    assert planned == {"ok": True, "plan": ["Open the shop", "Delete the order"], "step": 1}
    assert (await drv.run_step(2)) == {"ok": True, "step": 2}
    assert fake.step == 1
    bad = await drv.run_step(5)
    assert (bad["ok"], bad["error"]) == (False, "step must be from 1 to 2, not 5")
    assert (await drv.press("Tab"))["ok"]


async def test_screenshots_never_show_the_companion(tmp_path: Path) -> None:
    drv, _, fake = with_companion()
    drv.shots_dir = tmp_path
    assert (await drv.screenshot())["ok"]
    assert fake.hidden_for == ["shot"]


async def test_without_a_companion_the_run_tools_are_harmless() -> None:
    drv, _ = attached()
    assert (await drv.run_plan(["a"])) == {"ok": True, "companion": "off"}
    assert (await drv.run_step(1)) == {"ok": True, "companion": "off"}
    assert (await drv.resume()) == {"ok": True}
    async with drv.companion_hidden():
        pass


# --- wiring for the MCP server: step hook, policy, reading, requests, questions ---------------


async def test_every_step_is_handed_to_the_hook_with_its_result() -> None:
    drv, page = attached()
    seen: list[tuple[str, int, dict[str, Any]]] = []
    drv.on_step = lambda step, captured, result: seen.append(
        (step.name, len(captured.calls), result)
    )
    page.effect = lambda: drv.recorder.calls.append(api_call("/api/items"))
    await drv.snapshot()
    clicked = await drv.click("e5")
    assert [(name, calls) for name, calls, _ in seen] == [("snapshot", 0), ("click e5", 1)]
    assert seen[1][2] is clicked
    refused = await drv.open("file:///etc/passwd")
    assert not refused["ok"]
    assert len(seen) == 2  # refused before a step began


async def test_use_policy_swaps_the_environment_policy() -> None:
    drv, _ = attached()
    drv.use_policy(Policy(writes="observe"))
    assert drv.policy.writes == drv._active.writes == "observe"
    await drv.snapshot()
    result = await drv.click("e5", writes="allow")
    assert not result["ok"]
    assert "looser" in result["error"]


async def test_reading_hands_over_the_page_and_refuses_to_navigate_when_paused() -> None:
    drv, page, fake = with_companion()
    async with drv.reading() as read:
        assert cast(Any, read) is page
    user(fake, "takeover", how="click")
    async with drv.reading() as read:
        assert cast(Any, read) is page  # reading only is fine
    with pytest.raises(driver.DriverError, match="paused: you clicked"):
        async with drv.reading(navigate=True):
            pass


@dataclass
class FakeAPIResponse:
    status: int
    text: str
    disposed: bool = False

    async def json(self) -> Any:
        return json.loads(self.text)

    async def dispose(self) -> None:
        self.disposed = True


@dataclass
class FakeAPIRequest:
    response: FakeAPIResponse | None
    sent: list[tuple[str, str, Any]] = field(default_factory=list)

    async def fetch(self, url: str, method: str, data: Any, timeout: float) -> FakeAPIResponse:
        self.sent.append((method, url, data))
        if self.response is None:
            raise PlaywrightError("connect ECONNREFUSED 127.0.0.1:8077")
        return self.response


def requesting(response: FakeAPIResponse | None) -> tuple[Driver, FakeAPIRequest]:
    drv, page = attached()
    fake = FakeAPIRequest(response)
    cast(Any, page.context).request = fake
    return drv, fake


async def test_request_sends_with_the_browser_session() -> None:
    drv, fake = requesting(FakeAPIResponse(201, '{"id": 7}'))
    assert await drv.request("POST", "http://127.0.0.1:8077/api/orders", {"qty": 1}) == (
        201,
        {"id": 7},
    )
    assert fake.sent == [("POST", "http://127.0.0.1:8077/api/orders", {"qty": 1})]
    assert cast(FakeAPIResponse, fake.response).disposed
    assert drv.recorder.steps == []  # a check's request is not a driver step

    drv, fake = requesting(FakeAPIResponse(500, "<html>oops"))
    assert await drv.request("GET", "http://127.0.0.1:8077/") == (500, None)


async def test_request_refusals() -> None:
    drv, fake = requesting(None)
    with pytest.raises(ConnectionError, match="ECONNREFUSED"):
        await drv.request("GET", "http://127.0.0.1:8077/api/x")
    with pytest.raises(driver.DriverError, match="only http and https"):
        await drv.request("GET", "file:///etc/passwd")
    drv.use_policy(Policy(writes="observe"))
    with pytest.raises(driver.DriverError, match="observe"):
        await drv.request("DELETE", "http://127.0.0.1:8077/api/orders/7")
    assert len(fake.sent) == 1


async def test_ask_needs_the_user_in_the_companion() -> None:
    drv, _ = attached()
    assert await drv.ask("Post it?") == "unavailable"

    drv, _, fake = with_companion()
    assert await drv.ask("Post it?") == "allow"
    assert fake.asked == ["Post it?"]

    drv, _, fake = with_companion(shown=False)
    assert await drv.ask("Post it?") == "unavailable"
    assert fake.asked == []

    drv, _, fake = with_companion()
    user(fake, "takeover", how="key")
    assert await drv.ask("Post it?") == "takeover"
    user(fake, "stop", how="button")
    assert await drv.ask("Post it?") == "stop"
    assert fake.asked == []
