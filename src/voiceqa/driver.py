"""Drive the shared test browser for the agent: open, read, click, type, wait.

Claude Code calls these through the MCP tools while the user watches the window. Every call is
one recorded step and returns what it caused: API calls, console errors and page errors.
Needs the `browser` extra (Playwright).
"""

import asyncio
import json
import re
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from playwright.async_api import BrowserContext, Locator, Page
from playwright.async_api import Error as PlaywrightError

from voiceqa import chrome
from voiceqa.capture import NetworkCall, Recorder, Step
from voiceqa.redact import REDACTED, redact_text, redact_url

ACTION_TIMEOUT_MS = 10_000
SETTLE_SECONDS = 3.0
MAX_WAIT_SECONDS = 60.0
MAX_SNAPSHOT_CHARS = 16_000
MAX_CALLS = 50
PREVIEW_CHARS = 300
MAX_ERROR_CHARS = 600
# Streams never finish, so counting them would keep the page from ever looking quiet.
_STREAMING = frozenset({"eventsource", "websocket"})
_REF = re.compile(r"(?:f\d+)?e\d+")
_SNAPSHOT_REF = re.compile(r"\[ref=((?:f\d+)?e\d+)\]")
_TEXTBOX_VALUE = re.compile(r"^(\s*- textbox\b.*?\[ref=((?:f\d+)?e\d+)\][^\n]*?: )(.+)$", re.M)
_URL_LINE = re.compile(r"^(\s*- /url: )(.+)$", re.M)
_IS_PASSWORD = "el => el.tagName === 'INPUT' && el.type === 'password'"
# An overlay, not a style on the element: the page's own styles and layout stay untouched.
_HIGHLIGHT = """(el, ms) => {
  const r = el.getBoundingClientRect();
  const box = document.createElement('div');
  Object.assign(box.style, {
    position: 'fixed', left: `${r.left - 3}px`, top: `${r.top - 3}px`,
    width: `${r.width + 6}px`, height: `${r.height + 6}px`,
    outline: '3px solid #e11d48', borderRadius: '4px',
    pointerEvents: 'none', zIndex: '2147483647',
  });
  document.documentElement.appendChild(box);
  setTimeout(() => box.remove(), ms);
}"""


class DriverError(RuntimeError):
    pass


def _message(error: Exception) -> str:
    text = redact_text(str(error).strip()) or type(error).__name__
    return text if len(text) <= MAX_ERROR_CHARS else text[:MAX_ERROR_CHARS] + "..."


def _preview(body: Any) -> str | None:
    if body is None:
        return None
    text = json.dumps(body, separators=(",", ":"))
    return text if len(text) <= PREVIEW_CHARS else text[:PREVIEW_CHARS] + "..."


def _call(call: NetworkCall) -> dict[str, Any]:
    shown: dict[str, Any] = {"method": call.method, "url": call.url, "status": call.status}
    extra = {
        "failure": call.failure,
        "body_error": call.body_error,
        "request_body": _preview(call.request_body),
        "response_body": _preview(call.response_body),
    }
    return shown | {k: v for k, v in extra.items() if v is not None}


def _refused(action: str, error: str) -> dict[str, Any]:
    return {
        "ok": False,
        "action": action,
        "error": error,
        "url": None,
        "title": None,
        "calls": [],
        "console_errors": [],
        "page_errors": [],
    }


def _is_web_url(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme.lower() in ("http", "https") and bool(parts.hostname)


class Driver:
    """The agent's hands in the test browser; one per MCP server process.

    Refs such as `e12` come from the last `snapshot` and stay valid until the next snapshot or
    until that tab loads a new document.
    """

    def __init__(
        self,
        profile: Path = chrome.PROFILE_DIR,
        *,
        headless: bool = False,
        shots_dir: Path | None = None,
        highlight_seconds: float = 0.4,
        quiet_seconds: float = 0.3,
    ) -> None:
        self.profile = profile
        self.headless = headless
        self.shots_dir = shots_dir
        self.highlight_seconds = highlight_seconds
        self.quiet_seconds = quiet_seconds
        self.recorder = Recorder()
        self.endpoint: chrome.Endpoint | None = None
        self._lock = asyncio.Lock()
        self._refs: set[str] = set()
        self._ref_page: Page | None = None
        self._watched: set[Page] = set()

    async def open(self, url: str) -> dict[str, Any]:
        if not _is_web_url(url):
            return _refused("open", f"only http and https URLs can be opened: {redact_url(url)}")

        async def go() -> None:
            page = await self._page()
            self._forget()
            await page.goto(url, timeout=ACTION_TIMEOUT_MS)

        return await self._act(f"open {redact_url(url)}", go)

    async def snapshot(self) -> dict[str, Any]:
        async def read() -> dict[str, Any]:
            page = await self._page()
            text = await page.aria_snapshot(mode="ai", timeout=ACTION_TIMEOUT_MS)
            self._refs = set(_SNAPSHOT_REF.findall(text))
            self._ref_page = page
            self._watch(page)
            text = await self._mask_passwords(page, text)
            text = _URL_LINE.sub(lambda m: m.group(1) + redact_url(m.group(2).strip('"')), text)
            text = redact_text(text)
            truncated = len(text) > MAX_SNAPSHOT_CHARS
            if truncated:
                cut = text.rfind("\n", 0, MAX_SNAPSHOT_CHARS)
                text = text[: cut if cut > 0 else MAX_SNAPSHOT_CHARS]
            return {"snapshot": text, "truncated": truncated}

        return await self._act("snapshot", read, settle=False)

    async def click(
        self, ref: str | None = None, *, role: str | None = None, name: str | None = None
    ) -> dict[str, Any]:
        if ref is None and role is None:
            return _refused("click", "give a ref from a snapshot, or a role and a name")
        if ref is not None:
            label = f"click {ref}"
        else:
            label = f"click {role} {name!r}" if name is not None else f"click {role}"

        async def do() -> None:
            target = await self._locate(ref) if ref is not None else await self._by_role(role, name)
            await self._highlight(target)
            await target.click(timeout=ACTION_TIMEOUT_MS)

        return await self._act(redact_text(label), do)

    async def type(self, ref: str, text: str, *, submit: bool = False) -> dict[str, Any]:
        async def do() -> None:
            target = await self._locate(ref)
            await self._highlight(target)
            await target.fill(text, timeout=ACTION_TIMEOUT_MS)
            if submit:
                await target.press("Enter", timeout=ACTION_TIMEOUT_MS)

        # The typed text is left out of the step name: it may be a password.
        return await self._act(f"type {ref}" + (" and submit" if submit else ""), do)

    async def select(self, ref: str, option: str) -> dict[str, Any]:
        async def do() -> dict[str, Any]:
            target = await self._locate(ref)
            chosen = await target.select_option(option, timeout=ACTION_TIMEOUT_MS)
            return {"selected": [redact_text(value) for value in chosen]}

        return await self._act(f"select {ref}", do)

    async def press(self, key: str) -> dict[str, Any]:
        async def do() -> None:
            page = await self._page()
            await page.keyboard.press(key)

        return await self._act(f"press {key}", do)

    async def wait_for(
        self, text: str | None = None, *, network_idle: bool = False, timeout: float = 10.0
    ) -> dict[str, Any]:
        """Wait for visible text, for the network to go quiet, or, with neither, for `timeout`."""
        timeout = min(max(timeout, 0.0), MAX_WAIT_SECONDS)

        async def do() -> None:
            page = await self._page()
            deadline = time.monotonic() + timeout
            if text is not None:
                found = page.get_by_text(text).filter(visible=True).first
                # Playwright reads a timeout of 0 as "wait forever".
                await found.wait_for(timeout=max(timeout * 1000, 1))
            if network_idle:
                left = max(deadline - time.monotonic(), 0.0)
                if not await self._until_quiet(0.0, left, quiet=0.5):
                    raise DriverError(f"the network was still busy after {timeout:g}s")
            if text is None and not network_idle:
                await asyncio.sleep(timeout)

        if text is not None:
            label = f"wait for text {redact_text(text)!r}"
        else:
            label = "wait for network idle" if network_idle else f"wait {timeout:g}s"
        return await self._act(label, do, settle=False)

    async def screenshot(self) -> dict[str, Any]:
        async def shoot() -> dict[str, Any]:
            if self.shots_dir is None:
                self.shots_dir = Path(tempfile.mkdtemp(prefix="voiceqa-shots-"))
            path = self.shots_dir / f"step-{len(self.recorder.steps)}.png"
            shot = await self.recorder.screenshot(path, await self._page())
            return {"path": shot.path}

        return await self._act("screenshot", shoot, settle=False)

    def summary(self) -> dict[str, Any]:
        return self.recorder.summary()

    async def close(self) -> None:
        """Stop recording; the browser stays open for the person watching it."""
        await self.recorder.close()

    async def _act(
        self,
        name: str,
        work: Callable[[], Awaitable[dict[str, Any] | None]],
        *,
        settle: bool = True,
    ) -> dict[str, Any]:
        # Tool calls may arrive together; steps must not overlap or calls land in the wrong one.
        async with self._lock:
            step = self.recorder.start_step(name)
            extra: dict[str, Any] = {}
            error = None
            try:
                await self._ensure()
                extra = await work() or {}
                if settle:
                    await self._until_quiet(step.start, SETTLE_SECONDS)
            except (DriverError, chrome.ChromeError, PlaywrightError) as e:
                error = _message(e)
            await self.recorder.flush()
            self.recorder.end_step()
            return (await self._report(name, step, error)) | extra

    async def _report(self, name: str, step: Step, error: str | None) -> dict[str, Any]:
        seen = self.recorder.between(step.start, step.end)
        api = [c for c in seen.calls if c.is_api]
        url = title = None
        try:
            page = await self.recorder.active_page()
            url = redact_url(page.url)
            title = redact_text(await asyncio.wait_for(page.title(), 2.0))
        except (RuntimeError, PlaywrightError, TimeoutError):
            pass  # no tab, or the browser is gone: the error says why
        result: dict[str, Any] = {
            "ok": error is None,
            "action": name,
            "url": url,
            "title": title,
            "calls": [_call(c) for c in api[:MAX_CALLS]],
            "console_errors": [
                f"{c.text} ({c.source})" for c in seen.console if c.level == "error"
            ],
            "page_errors": [e.message for e in seen.errors],
        }
        if len(api) > MAX_CALLS:
            result["calls_not_shown"] = len(api) - MAX_CALLS
        if error is not None:
            result["error"] = error
        return result

    async def _ensure(self) -> BrowserContext:
        context = self.recorder.context
        if context is not None and context.browser is not None and context.browser.is_connected():
            return context
        if context is not None:
            await self.recorder.close()  # the browser was closed: start it again
        self._forget()
        self.endpoint = await asyncio.to_thread(
            chrome.ensure_running, self.profile, headless=self.headless
        )
        await self.recorder.attach(self.endpoint.http_url)
        return cast(BrowserContext, self.recorder.context)

    async def _page(self) -> Page:
        context = await self._ensure()
        return await self.recorder.active_page() if context.pages else await context.new_page()

    async def _locate(self, ref: str) -> Locator:
        if not _REF.fullmatch(ref):
            raise DriverError(f"{ref!r} is not an element ref like e12: take a new snapshot")
        stale = DriverError(f"ref {ref} is stale: the page changed, take a new snapshot")
        page = self._ref_page
        if ref not in self._refs or page is None or page.is_closed():
            raise stale
        target = page.get_by_ref(ref)
        try:
            found = await target.count()
        except PlaywrightError:
            found = 0
        if found != 1:
            raise stale
        return target

    async def _by_role(self, role: str | None, name: str | None) -> Locator:
        page = await self._page()
        # Playwright types role as a Literal of ARIA roles; an unknown one fails when used.
        return page.get_by_role(cast(Any, role), name=name, exact=True)

    async def _highlight(self, target: Locator) -> None:
        if self.highlight_seconds <= 0:
            return
        try:
            await target.scroll_into_view_if_needed(timeout=2000)
            await target.evaluate(_HIGHLIGHT, int(self.highlight_seconds * 1000), timeout=2000)
        except PlaywrightError:
            return  # the action itself reports why the element cannot be used
        await asyncio.sleep(self.highlight_seconds)

    async def _mask_passwords(self, page: Page, text: str) -> str:
        hidden: set[str] = set()
        for match in _TEXTBOX_VALUE.finditer(text):
            ref = match.group(2)
            try:
                if await page.get_by_ref(ref).evaluate(_IS_PASSWORD, timeout=1000):
                    hidden.add(ref)
            except PlaywrightError:
                hidden.add(ref)  # cannot tell: hide it
        return _TEXTBOX_VALUE.sub(
            lambda m: (m.group(1) + REDACTED) if m.group(2) in hidden else m.group(0), text
        )

    async def _until_quiet(self, since: float, timeout: float, quiet: float | None = None) -> bool:
        """True once no call begun after `since` is open and none starts for `quiet` seconds."""
        quiet = self.quiet_seconds if quiet is None else quiet
        deadline = time.monotonic() + timeout
        seen, calm = len(self.recorder.calls), time.monotonic()
        while True:
            now = time.monotonic()
            calls = self.recorder.calls
            busy = len(calls) != seen or any(
                c.finished is None and c.time >= since and c.resource_type not in _STREAMING
                for c in calls
            )
            if busy:
                seen, calm = len(calls), now
            elif now - calm >= quiet:
                return True
            if now >= deadline:
                return False
            await asyncio.sleep(0.05)

    def _watch(self, page: Page) -> None:
        if page not in self._watched:
            self._watched.add(page)
            page.on("domcontentloaded", self._on_new_document)

    def _on_new_document(self, page: Page) -> None:
        if page is self._ref_page:
            self._forget()

    def _forget(self) -> None:
        self._refs = set()
        self._ref_page = None
