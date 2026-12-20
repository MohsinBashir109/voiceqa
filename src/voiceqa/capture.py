"""Record what happens in the shared browser: network calls, console, page errors, screenshots.

Needs the `browser` extra (Playwright). Every value is redacted before it is kept.
Events carry wall-clock times, so steps and windows signalled by another agent line up.
"""

import asyncio
import json
import time
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from playwright.async_api import (
    BrowserContext,
    ConsoleMessage,
    Locator,
    Page,
    Playwright,
    Request,
    WebError,
    async_playwright,
)
from playwright.async_api import Error as PlaywrightError

from voiceqa.chrome import require_loopback
from voiceqa.redact import redact_headers, redact_json, redact_text, redact_url

MAX_BODY_BYTES = 2 * 1024 * 1024
KEPT_BODIES_BYTES = 64 * 1024 * 1024
API_TYPES = frozenset({"fetch", "xhr"})


@dataclass
class NetworkCall:
    id: int
    time: float
    method: str
    url: str
    resource_type: str
    tab: int | None
    request_headers: dict[str, str]
    request_body: Any = None
    status: int | None = None
    response_headers: dict[str, str] = field(default_factory=dict)
    response_body: Any = None
    finished: float | None = None
    failure: str | None = None
    body_error: str | None = None

    @property
    def is_api(self) -> bool:
        return self.resource_type in API_TYPES


@dataclass
class ConsoleEntry:
    time: float
    tab: int | None
    level: str
    text: str
    source: str


@dataclass
class PageError:
    time: float
    tab: int | None
    message: str
    stack: str


@dataclass
class Screenshot:
    time: float
    tab: int
    path: str
    page_url: str


@dataclass
class Step:
    name: str
    start: float
    end: float | None = None

    def contains(self, t: float) -> bool:
        return self.start <= t and (self.end is None or t < self.end)


@dataclass
class Captured:
    calls: list[NetworkCall]
    console: list[ConsoleEntry]
    errors: list[PageError]
    screenshots: list[Screenshot]


def _json_body(raw: bytes | None, content_type: str) -> Any:
    if not raw or "json" not in content_type.lower() or len(raw) > MAX_BODY_BYTES:
        return None
    try:
        return redact_json(json.loads(raw))
    except ValueError:
        return None


def _first_line(error: Exception) -> str:
    return str(error).strip().splitlines()[0] if str(error).strip() else type(error).__name__


class Recorder:
    """Attach to a running browser and keep everything it does, grouped into named steps."""

    def __init__(self, on_call: Callable[[NetworkCall], None] | None = None) -> None:
        self.calls: list[NetworkCall] = []
        self.console: list[ConsoleEntry] = []
        self.errors: list[PageError] = []
        self.screenshots: list[Screenshot] = []
        self.steps: list[Step] = []
        # Called as each call ends, which can be after the step it began in was recorded.
        self.on_call = on_call
        self._open: dict[Request, NetworkCall] = {}
        self._tabs: dict[Page, int] = {}
        self._pending: set[asyncio.Task[None]] = set()
        self._playwright: Playwright | None = None
        self._context: BrowserContext | None = None

    async def attach(self, endpoint: str) -> None:
        """Connect over CDP to `endpoint` (loopback only) and start recording."""
        require_loopback(endpoint)
        self._playwright = await async_playwright().start()
        browser = await self._playwright.chromium.connect_over_cdp(endpoint)
        context = browser.contexts[0]
        for page in context.pages:
            self._tab(page)
            await self._keep_bodies(page)
        context.on("page", lambda page: self._spawn(self._keep_bodies(page)))
        context.on("request", self._on_request)
        context.on("requestfinished", lambda r: self._spawn(self._on_finished(r)))
        context.on("requestfailed", self._on_failed)
        context.on("console", self._on_console)
        context.on("weberror", self._on_weberror)
        self._context = context

    @property
    def context(self) -> BrowserContext | None:
        """The observed browser context, or None before `attach`."""
        return self._context

    async def flush(self) -> None:
        """Wait for response bodies still being read."""
        while self._pending:
            await asyncio.gather(*self._pending)

    async def close(self) -> None:
        """Stop recording and disconnect. The browser keeps running for the person using it."""
        await self.flush()
        if self._playwright is not None:
            # Stopping the driver drops the CDP connection; Browser.close could end the browser.
            await self._playwright.stop()
        self._playwright = self._context = None

    def start_step(self, name: str, at: float | None = None) -> Step:
        """Open a named step, closing the one before it."""
        self.end_step(at)
        step = Step(name, time.time() if at is None else at)
        self.steps.append(step)
        return step

    def end_step(self, at: float | None = None) -> None:
        if self.steps and self.steps[-1].end is None:
            self.steps[-1].end = time.time() if at is None else at

    def step_at(self, t: float) -> Step | None:
        return next((s for s in reversed(self.steps) if s.contains(t)), None)

    def between(self, start: float, end: float | None = None) -> Captured:
        """Everything that began in [start, end): for windows another agent reports."""
        window = Step("", start, end)
        return Captured(
            calls=[c for c in self.calls if window.contains(c.time)],
            console=[c for c in self.console if window.contains(c.time)],
            errors=[e for e in self.errors if window.contains(e.time)],
            screenshots=[s for s in self.screenshots if window.contains(s.time)],
        )

    def summary(self) -> dict[str, Any]:
        """Plain data for JSON: steps, and every event tagged with the step it began in."""

        def tagged(events: list[Any]) -> list[dict[str, Any]]:
            return [
                {**asdict(e), "step": s.name if (s := self.step_at(e.time)) else None}
                for e in events
            ]

        return {
            "steps": [asdict(s) for s in self.steps],
            "calls": tagged(self.calls),
            "console": tagged(self.console),
            "errors": tagged(self.errors),
            "screenshots": tagged(self.screenshots),
        }

    async def screenshot(
        self, path: Path, page: Page | None = None, *, mask: Sequence[Locator] = ()
    ) -> Screenshot:
        """Capture `page`, or the tab the person is looking at, with `mask` painted over."""
        page = page or await self.active_page()
        await page.screenshot(path=path, mask=mask)
        shot = Screenshot(time.time(), self._tab(page), str(path), redact_url(page.url))
        self.screenshots.append(shot)
        return shot

    async def active_page(self) -> Page:
        if self._context is None:
            raise RuntimeError("not attached")
        pages = self._context.pages
        if not pages:
            raise RuntimeError("the browser has no open tab")
        for page in reversed(pages):
            try:
                if await page.evaluate("document.visibilityState") == "visible":
                    return page
            except PlaywrightError:
                continue
        return pages[-1]

    async def _keep_bodies(self, page: Page) -> None:
        """Have Chrome keep response bodies past a navigation.

        Without this, a body read after the page has moved on (save, then go to the list) is gone:
        Chrome drops the old document's resources when the new one commits.
        """
        try:
            cdp = await page.context.new_cdp_session(page)
            await cdp.send(
                "Network.configureDurableMessages",
                {"maxTotalBufferSize": KEPT_BODIES_BYTES, "maxResourceBufferSize": MAX_BODY_BYTES},
            )
        except PlaywrightError:
            pass  # a closed tab, or a Chrome without it: such bodies get a body_error instead

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.ensure_future(work)
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    def _tab(self, page: Page) -> int:
        return self._tabs.setdefault(page, len(self._tabs) + 1)

    def _tab_of(self, request: Request) -> int | None:
        try:
            return self._tab(request.frame.page)
        except PlaywrightError:  # service worker requests have no frame
            return None

    def _on_request(self, request: Request) -> None:
        headers = request.headers
        call = NetworkCall(
            id=len(self.calls) + 1,
            time=time.time(),
            method=request.method,
            url=redact_url(request.url),
            resource_type=request.resource_type,
            tab=self._tab_of(request),
            request_headers=redact_headers(headers),
            request_body=_json_body(request.post_data_buffer, headers.get("content-type", "")),
        )
        self.calls.append(call)
        self._open[request] = call

    async def _on_finished(self, request: Request) -> None:
        call = self._open.pop(request, None)
        if call is None:  # began before we attached
            return
        call.finished = time.time()
        try:
            response = await request.response()
            if response is not None:
                call.status = response.status
                call.request_headers = redact_headers(await request.all_headers())
                call.response_headers = redact_headers(await response.all_headers())
                content_type = call.response_headers.get("content-type", "")
                if "json" in content_type.lower():
                    call.response_body = _json_body(await response.body(), content_type)
        except PlaywrightError as e:
            # The page navigated or closed and Chrome dropped the body: keep the call, note why.
            call.body_error = redact_text(_first_line(e))
        self._done(call)

    def _on_failed(self, request: Request) -> None:
        call = self._open.pop(request, None)
        if call is None:
            return
        call.finished = time.time()
        call.failure = redact_text(request.failure or "failed")
        self._done(call)

    def _done(self, call: NetworkCall) -> None:
        if self.on_call is not None:
            self.on_call(call)

    def _on_console(self, message: ConsoleMessage) -> None:
        location = message.location
        source = f"{redact_url(location.get('url', ''))}:{location.get('lineNumber', 0)}"
        tab = self._tab(message.page) if message.page else None
        self.console.append(
            ConsoleEntry(time.time(), tab, message.type, redact_text(message.text), source)
        )

    def _on_weberror(self, error: WebError) -> None:
        tab = self._tab(error.page) if error.page else None
        exc = error.error
        self.errors.append(
            PageError(time.time(), tab, redact_text(exc.message), redact_text(exc.stack or ""))
        )
