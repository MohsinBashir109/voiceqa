"""The companion: a panel in the test browser that shows the plan and asks the user, never Claude.

It runs in an isolated world of its own (CDP `worldName`), so the page's scripts cannot see its
binding, its token or its state, and in a closed shadow root, so they cannot reach its buttons.
Messages back carry a random token; a confirmation also carries a one-time id.
Needs the `browser` extra (Playwright).
"""

import asyncio
import contextlib
import hmac
import json
import secrets
from collections.abc import AsyncIterator, Coroutine
from dataclasses import dataclass, field
from importlib.resources import files
from typing import Any, Literal

from playwright.async_api import BrowserContext, CDPSession, Page
from playwright.async_api import Error as PlaywrightError

State = Literal["driving", "waiting", "paused", "stopped"]
Answer = Literal["allow", "dont", "timeout", "escape", "stop", "takeover"]

WORLD = "voiceqa"
BINDING = "__voiceqaSend"
READY_SECONDS = 2.0
MAX_STEPS = 20
MAX_STEP_CHARS = 120
MAX_WORDS_CHARS = 200
ANSWERS: dict[str, str] = {
    "dont": "you chose Don't",
    "timeout": "no answer in time",
    "escape": "you pressed Escape",
    "stop": "you stopped the run",
    "takeover": "you took over",
}
_TOOK_OVER = {
    "click": "you clicked in the test browser",
    "scroll": "you scrolled in the test browser",
    "key": "you typed in the test browser",
    "escape": "you pressed Escape in the test browser",
}
_STOPPED = {
    "button": "you pressed Stop in the test browser",
    "end": "you ended the run in the test browser",
    "escape": "you pressed Escape twice in the test browser",
}


def _asset(name: str) -> str:
    return files("voiceqa.companion").joinpath(name).read_text("utf-8")


@dataclass
class _Tab:
    session: CDPSession | None = None
    context_id: int | None = None
    styled: bool = False
    ready: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class _Ask:
    id: str
    words: str
    seconds: int
    answer: asyncio.Future[Answer]


class Companion:
    """The panel's state, kept here; each page only draws what it is sent."""

    def __init__(self, confirm_seconds: float = 15.0) -> None:
        self.confirm_seconds = confirm_seconds
        self.token = secrets.token_urlsafe(24)
        self.state: State = "driving"
        self.reason = ""
        self.plan: list[str] = []
        self.step = 0
        self.window = False
        # Where the driver's cursor last went, in viewport pixels: a new document starts it there.
        self.cursor: tuple[float, float] | None = None
        self._ask: _Ask | None = None
        self._tabs: dict[Page, _Tab] = {}
        self._context: BrowserContext | None = None
        self._pending: set[asyncio.Task[Any]] = set()
        config = {"binding": BINDING, "token": self.token, "css": _asset("companion.css")}
        self._source = f"{_asset('companion.js').strip().rstrip(';')}({json.dumps(config)})"

    async def attach(self, context: BrowserContext) -> None:
        """Install in every tab of `context`, now and as tabs open; once per browser context."""
        if context is self._context:
            return
        self._context, self._tabs = context, {}
        context.on("page", lambda page: self._spawn(self._install(page)))
        for page in context.pages:
            await self._install(page)

    async def detach(self) -> None:
        """Take the panel out of every tab: the browser stays open, and nobody is driving it."""
        for tab in list(self._tabs.values()):
            await self._call(tab, "hide", True)
        self._context, self._tabs = None, {}

    async def show(self, page: Page) -> bool:
        """Make sure `page` shows the panel in the current state; False when it cannot."""
        tab = self._tabs.get(page) or await self._install(page)
        if tab.session is None:
            return False
        if tab.context_id is not None and await self._render(tab):
            return tab.styled
        # No panel in this document yet (it loaded before the tab was set up): add one now.
        tab.ready.clear()
        tab.context_id = None
        try:
            tree = await tab.session.send("Page.getFrameTree")
            world = await tab.session.send(
                "Page.createIsolatedWorld",
                {"frameId": tree["frameTree"]["frame"]["id"], "worldName": WORLD},
            )
            await tab.session.send(
                "Runtime.evaluate",
                {"expression": self._source, "contextId": world["executionContextId"]},
            )
            await asyncio.wait_for(tab.ready.wait(), READY_SECONDS)
        except (PlaywrightError, KeyError, TimeoutError):
            return False
        return tab.context_id is not None and await self._render(tab) and tab.styled

    def status(self) -> dict[str, Any]:
        """What every tool result says about the run: paused by the user, or stopped."""
        if self.state == "paused":
            return {"paused": True, "user_took_over": True, "reason": self.reason}
        if self.state == "stopped":
            return {"stopped": True, "reason": self.reason}
        return {}

    def refusal(self) -> str | None:
        """Why the driver must not act now, or None."""
        if self.state == "paused":
            return (
                f"paused: {self.reason}. Snapshot to see what changed, tell the user, and call "
                "browser_resume only once they say to continue"
            )
        if self.state == "stopped":
            return f"the run was stopped: {self.reason}. Start a new one with run_plan"
        return None

    async def set_plan(self, steps: list[str]) -> None:
        """A new run: the plan's checklist, step 1 current; clears a pause or a stop."""
        self.plan = [" ".join(s.split())[:MAX_STEP_CHARS] for s in steps[:MAX_STEPS]]
        self.step = 0
        self.state, self.reason = "driving", ""
        await self._broadcast()

    async def set_step(self, step: int) -> None:
        """Mark step `step` (from 1) current and every one before it done."""
        if not 1 <= step <= len(self.plan):
            raise ValueError(f"step must be from 1 to {len(self.plan)}, not {step}")
        self.step = step - 1
        await self._broadcast()

    async def resume(self) -> None:
        if self.state == "paused":
            self.state, self.reason = "driving", ""
            await self._broadcast()

    async def confirm(self, words: str) -> Answer:
        """Ask the user in every tab; only a trusted click on Allow once is a yes."""
        seconds = max(round(self.confirm_seconds), 1)
        future: asyncio.Future[Answer] = asyncio.get_running_loop().create_future()
        self._ask = _Ask(secrets.token_hex(8), words[:MAX_WORDS_CHARS], seconds, future)
        self.state = "waiting"
        await self._broadcast()
        try:
            return await asyncio.wait_for(asyncio.shield(future), self.confirm_seconds)
        except TimeoutError:
            return "timeout"
        finally:
            self._ask = None
            if self.state == "waiting":
                self.state = "driving"
            await self._broadcast()

    async def point(self, page: Page, x: float, y: float, seconds: float) -> float:
        """Glide the cursor in `page` to (x, y); the seconds that takes (0: jumped or not shown)."""
        took = await self._call(
            self._tabs.get(page), "point", {"x": x, "y": y, "ms": round(seconds * 1000)}
        )
        self.cursor = (x, y)
        return took / 1000 if isinstance(took, int | float) else 0.0

    @contextlib.asynccontextmanager
    async def acting(self, page: Page) -> AsyncIterator[None]:
        """The driver's own input: not a takeover, and never an answer to the prompt."""
        self.window = True
        await self._render(self._tabs.get(page))
        try:
            yield
        finally:
            self.window = False
            await self._broadcast()

    @contextlib.asynccontextmanager
    async def hidden(self, page: Page) -> AsyncIterator[None]:
        """Take the panel out of the page, for screenshots and accessibility checks."""
        tab = self._tabs.get(page)
        hidden = await self._call(tab, "hide", True)
        try:
            yield
        finally:
            if hidden:
                await self._call(tab, "hide", False)

    async def evaluate(self, page: Page, expression: str) -> Any:
        """Evaluate in the panel's own world (for tests: the page itself cannot)."""
        tab = self._tabs.get(page)
        if tab is None or tab.session is None or tab.context_id is None:
            raise RuntimeError("the companion is not on this page")
        reply = await tab.session.send(
            "Runtime.evaluate",
            {"expression": expression, "contextId": tab.context_id, "returnByValue": True},
        )
        return reply.get("result", {}).get("value")

    async def _install(self, page: Page) -> _Tab:
        tab = self._tabs.setdefault(page, _Tab())
        if tab.session is not None or self._context is None:
            return tab
        try:
            session = await self._context.new_cdp_session(page)
            session.on("Runtime.bindingCalled", lambda event: self._on_message(tab, event))
            # Page events make Chrome create the named world in every new document.
            await session.send("Page.enable")
            await session.send("Runtime.enable")
            await session.send(
                "Runtime.addBinding", {"name": BINDING, "executionContextName": WORLD}
            )
            await session.send(
                "Page.addScriptToEvaluateOnNewDocument",
                {"source": self._source, "worldName": WORLD},
            )
        except PlaywrightError:
            return tab  # a closed tab: show() reports it as unavailable
        tab.session = session
        return tab

    def _on_message(self, tab: _Tab, event: dict[str, Any]) -> None:
        if event.get("name") != BINDING:
            return
        try:
            message = json.loads(event["payload"])
            token = str(message["token"])
        except (KeyError, TypeError, ValueError):
            return
        if not hmac.compare_digest(token, self.token):
            return
        kind = message.get("type")
        if kind == "ready":
            tab.context_id = event.get("executionContextId")
            tab.styled = message.get("styled") is True
            tab.ready.set()
            self._spawn(self._render(tab))
        elif kind == "takeover" and self.state in ("driving", "waiting"):
            self.state = "paused"
            self.reason = _TOOK_OVER.get(str(message.get("how")), _TOOK_OVER["click"])
            self._settle("takeover")
            self._spawn(self._broadcast())
        elif kind == "stop" and self.state != "stopped":
            self.state = "stopped"
            self.reason = _STOPPED.get(str(message.get("how")), _STOPPED["button"])
            self._settle("stop")
            self._spawn(self._broadcast())
        elif kind == "answer" and self._ask is not None and self.state == "waiting":
            if not hmac.compare_digest(str(message.get("id")), self._ask.id):
                return
            if message.get("allow") is True:
                self._settle("allow")
            else:
                self._settle("escape" if message.get("how") == "escape" else "dont")

    def _settle(self, answer: Answer) -> None:
        if self._ask is not None and not self._ask.answer.done():
            self._ask.answer.set_result(answer)

    def _view(self) -> dict[str, Any]:
        ask = self._ask
        return {
            "state": self.state,
            "plan": self.plan,
            "step": self.step,
            "window": self.window,
            "cursor": self.cursor,
            "ask": None
            if ask is None
            else {"id": ask.id, "words": ask.words, "seconds": ask.seconds},
        }

    async def _broadcast(self) -> None:
        for tab in list(self._tabs.values()):
            await self._render(tab)

    async def _render(self, tab: _Tab | None) -> bool:
        return await self._call(tab, "render", self._view()) is True

    async def _call(self, tab: _Tab | None, method: str, arg: Any) -> Any:
        if tab is None or tab.session is None or tab.context_id is None:
            return None
        expression = f"globalThis.__voiceqa.{method}({json.dumps(arg)})"
        try:
            reply = await tab.session.send(
                "Runtime.evaluate",
                {"expression": expression, "contextId": tab.context_id, "returnByValue": True},
            )
        except PlaywrightError:
            tab.context_id = None  # that document is gone
            return None
        if "exceptionDetails" in reply:
            return None
        return reply.get("result", {}).get("value")

    def _spawn(self, work: Coroutine[Any, Any, Any]) -> None:
        task = asyncio.ensure_future(work)
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)
