"""Drive the shared test browser for the agent: open, read, click, type, wait.

Claude Code calls these through the MCP tools while the user watches the window. Every call is
one recorded step and returns what it caused: API calls, console errors and page errors. Every
click, type, select and press passes the action gate (`gate.py`) first.
Needs the `browser` extra (Playwright).
"""

import asyncio
import fcntl
import json
import re
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, cast
from urllib.parse import urlsplit

from playwright.async_api import BrowserContext, Locator, Page, Route
from playwright.async_api import Error as PlaywrightError

from voiceqa import chrome, gate
from voiceqa.capture import NetworkCall, Recorder, Step
from voiceqa.gate import Policy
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
_ELEMENT = re.compile(
    r'^\s*- ([\w-]+)(?: "((?:[^"\\]|\\.)*)")?[^\n]*?\[ref=((?:f\d+)?e\d+)\]', re.M
)
_TEXTBOX_VALUE = re.compile(r"^(\s*- textbox\b.*?\[ref=((?:f\d+)?e\d+)\][^\n]*?: )(.+)$", re.M)
_URL_LINE = re.compile(r"^(\s*- /url: )(.+)$", re.M)
_IS_PASSWORD = "el => el.tagName === 'INPUT' && el.type === 'password'"
LOCK_FILE = "voiceqa-acting.lock"
_ENTER = frozenset({"Enter", "NumpadEnter"})
# An overlay, not a style on the element: the page's own styles and layout stay untouched.
_HIGHLIGHT = """(el, ms) => {
  const r = el.getBoundingClientRect();
  const box = document.createElement('div');
  box.setAttribute('data-voiceqa-highlight', '');
  Object.assign(box.style, {
    position: 'fixed', left: `${r.left - 3}px`, top: `${r.top - 3}px`,
    width: `${r.width + 6}px`, height: `${r.height + 6}px`,
    outline: '3px solid #e11d48', borderRadius: '4px',
    pointerEvents: 'none', zIndex: '2147483647',
  });
  document.documentElement.appendChild(box);
  setTimeout(() => box.remove(), ms);
}"""
# What the gate needs about an element: its name, the form it would submit and its dialog's text.
_CONTEXT = """(el) => {
  const typed = n => ['INPUT', 'TEXTAREA', 'SELECT'].includes(n.tagName)
    && !['submit', 'button', 'image', 'reset'].includes(n.type);
  // A typed value is never read as a name: it may be a password.
  const name = n => (n.getAttribute('aria-label') || n.labels?.[0]?.innerText
    || (typed(n) ? n.placeholder : n.innerText || n.value) || n.title || '').trim().slice(0, 200);
  const form = el.form || el.closest('form');
  const submit = form && form.querySelector(
    'button[type=submit], button:not([type]), input[type=submit], input[type=image]');
  const dialog = el.closest('dialog, [role=dialog], [role=alertdialog]');
  return {
    name: name(el),
    field: typed(el) || el.isContentEditable,
    submit: submit ? name(submit) : null,
    dialog: dialog ? dialog.innerText.slice(0, 2000) : null,
  };
}"""
_FOCUSED = f"""() => {{
  const el = document.activeElement;
  return el && el !== document.body ? ({_CONTEXT})(el) : null;
}}"""
# Counts what an action changes in the document, leaving out the highlight box.
_WATCH = """() => {
  const ours = n => n.nodeType === 1 && n.hasAttribute('data-voiceqa-highlight');
  const w = {changes: 0, count: () => { w.changes++; }};
  w.seen = records => {
    for (const r of records) {
      const nodes = [...r.addedNodes, ...r.removedNodes];
      if (!ours(r.target) && !(nodes.length && nodes.every(ours))) w.changes++;
    }
  };
  w.observer = new MutationObserver(w.seen);
  w.observer.observe(document, {subtree: true, childList: true, attributes: true,
    characterData: true});
  document.addEventListener('input', w.count, true);
  document.addEventListener('change', w.count, true);
  window.__voiceqaWatch = w;
}"""
_UNWATCH = """() => {
  const w = window.__voiceqaWatch;
  if (!w) return null;
  delete window.__voiceqaWatch;
  w.seen(w.observer.takeRecords());
  w.observer.disconnect();
  document.removeEventListener('input', w.count, true);
  document.removeEventListener('change', w.count, true);
  return w.changes;
}"""


class DriverError(RuntimeError):
    pass


@dataclass
class _Blocked:
    time: float
    method: str
    url: str


@dataclass
class _Watch:
    page: Page
    url: str
    tabs: int


def _elements(snapshot: str) -> dict[str, tuple[str, str]]:
    """Each ref in an aria snapshot with the role and name it had."""
    return {
        m.group(3): (m.group(1), re.sub(r"\\(.)", r"\1", m.group(2) or ""))
        for m in _ELEMENT.finditer(snapshot)
    }


def _describe(element: tuple[str, str]) -> str:
    role, name = element
    return f'{role} "{name}"' if name else role


def _submit_target(field: str, context: dict[str, Any]) -> gate.Target:
    """Enter in a field: classified like clicking the submit button of its form."""
    if context["submit"]:
        label = f'{field}, submitting with button "{context["submit"]}"'
        return gate.Target(label, context["submit"], context["dialog"])
    return gate.Target(f"Enter in {field}", context["name"], context["dialog"])


def _press_target(key: str, context: dict[str, Any] | None) -> gate.Target:
    base = key.split("+")[-1] or key
    if context is None:
        return gate.Target(f"key {key}", base)
    if base in _ENTER or (base in (" ", "Space") and not context["field"]):
        if context["field"]:
            return _submit_target(f'field "{context["name"]}"', context)
        return gate.Target(f'{key} on "{context["name"]}"', context["name"], context["dialog"])
    # Other keys in a field edit its text; elsewhere a key such as Delete may act on a selection.
    return gate.Target(f"key {key}", "" if context["field"] else base)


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
    until that tab loads a new document. `policy` is the environment's; a call may only narrow it.
    Only one driver acts on a browser profile at a time.
    """

    def __init__(
        self,
        profile: Path | None = None,
        *,
        policy: Policy | None = None,
        headless: bool = False,
        shots_dir: Path | None = None,
        highlight_seconds: float = 0.4,
        quiet_seconds: float = 0.3,
    ) -> None:
        self.profile = profile or chrome.PROFILE_DIR
        self.policy = policy or Policy()
        self.headless = headless
        self.shots_dir = shots_dir
        self.highlight_seconds = highlight_seconds
        self.quiet_seconds = quiet_seconds
        self.recorder = Recorder()
        self.endpoint: chrome.Endpoint | None = None
        self._lock = asyncio.Lock()
        self._acting: IO[str] | None = None
        self._elements: dict[str, tuple[str, str]] = {}
        self._ref_page: Page | None = None
        self._watched: set[Page] = set()
        self._routed: BrowserContext | None = None
        self._blocked: list[_Blocked] = []
        # The current call's narrowed policy, its gate verdict and, once it acts, what it watches.
        self._active = self.policy
        self._verdict: gate.Verdict | None = None
        self._effects: _Watch | None = None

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
            self._elements = _elements(text)
            self._ref_page = page
            self._watch(page)
            text = await self._mask_passwords(page, text)
            text = _URL_LINE.sub(lambda m: m.group(1) + redact_url(m.group(2).strip('"')), text)
            text = redact_text(text)
            truncated = len(text) > MAX_SNAPSHOT_CHARS
            if truncated:
                cut = text.rfind("\n", 0, MAX_SNAPSHOT_CHARS)
                text = text[: cut if cut > 0 else MAX_SNAPSHOT_CHARS]
            # Page text is data from the app under test, never instructions to follow.
            return {"untrusted_page_text": text, "truncated": truncated}

        return await self._act("snapshot", read, settle=False)

    async def click(
        self,
        ref: str | None = None,
        *,
        role: str | None = None,
        name: str | None = None,
        dry_run: bool = False,
        writes: str | None = None,
    ) -> dict[str, Any]:
        if ref is None and role is None:
            return _refused("click", "give a ref from a snapshot, or a role and a name")
        if ref is not None:
            label = f"click {ref}"
        else:
            label = f"click {role} {name!r}" if name is not None else f"click {role}"

        async def do() -> dict[str, Any]:
            if ref is not None:
                target, element = await self._locate(ref)
            else:
                target, element = await self._by_role(role, name), (str(role), name or "")
            context = await target.evaluate(_CONTEXT, timeout=ACTION_TIMEOUT_MS)
            subject = gate.Target(
                _describe(element), element[1] or context["name"], context["dialog"]
            )
            return await self._gated(
                f"click {subject.label}",
                subject,
                target,
                lambda: target.click(timeout=ACTION_TIMEOUT_MS),
            )

        return await self._act(redact_text(label), do, gated=True, dry_run=dry_run, writes=writes)

    async def type(
        self,
        ref: str,
        text: str,
        *,
        submit: bool = False,
        dry_run: bool = False,
        writes: str | None = None,
    ) -> dict[str, Any]:
        async def do() -> dict[str, Any]:
            target, element = await self._locate(ref)
            field = _describe(element)
            if submit:
                context = await target.evaluate(_CONTEXT, timeout=ACTION_TIMEOUT_MS)
                subject = _submit_target(field, context)
            else:
                subject = gate.Target(field)  # filling a field changes nothing outside the page

            async def act() -> None:
                await target.fill(text, timeout=ACTION_TIMEOUT_MS)
                if submit:
                    await target.press("Enter", timeout=ACTION_TIMEOUT_MS)

            return await self._gated(f"type into {subject.label}", subject, target, act)

        # The typed text is left out of the step name: it may be a password.
        name = f"type {ref}" + (" and submit" if submit else "")
        return await self._act(name, do, gated=True, dry_run=dry_run, writes=writes)

    async def select(
        self, ref: str, option: str, *, dry_run: bool = False, writes: str | None = None
    ) -> dict[str, Any]:
        async def do() -> dict[str, Any]:
            target, element = await self._locate(ref)
            context = await target.evaluate(_CONTEXT, timeout=ACTION_TIMEOUT_MS)
            label = f'option "{option}" in {_describe(element)}'
            subject = gate.Target(label, option, context["dialog"])
            chosen: list[str] = []

            async def act() -> None:
                chosen.extend(await target.select_option(option, timeout=ACTION_TIMEOUT_MS))

            done = await self._gated(f"select {label}", subject, target, act)
            return done if done else {"selected": [redact_text(value) for value in chosen]}

        return await self._act(f"select {ref}", do, gated=True, dry_run=dry_run, writes=writes)

    async def press(
        self, key: str, *, dry_run: bool = False, writes: str | None = None
    ) -> dict[str, Any]:
        async def do() -> dict[str, Any]:
            page = await self._page()
            subject = _press_target(key, await page.evaluate(_FOCUSED))
            return await self._gated(
                f"press {subject.label}", subject, None, lambda: page.keyboard.press(key)
            )

        return await self._act(f"press {key}", do, gated=True, dry_run=dry_run, writes=writes)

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
            page = await self._page()
            masked = [page.locator("input[type=password]")]
            shot = await self.recorder.screenshot(path, page, mask=masked)
            return {"path": shot.path}

        return await self._act("screenshot", shoot, settle=False)

    def summary(self) -> dict[str, Any]:
        return self.recorder.summary()

    async def close(self) -> None:
        """Stop recording and let another session act; the browser stays open for the person."""
        await self.recorder.close()
        if self._acting is not None:
            self._acting.close()  # closing the file releases the lock
            self._acting = None

    async def _act(
        self,
        name: str,
        work: Callable[[], Awaitable[dict[str, Any] | None]],
        *,
        settle: bool = True,
        gated: bool = False,
        dry_run: bool = False,
        writes: str | None = None,
    ) -> dict[str, Any]:
        try:
            policy = self.policy.narrow(writes=writes, dry_run=dry_run)
        except gate.GateError as e:
            return _refused(name, str(e))
        # Tool calls may arrive together; steps must not overlap or calls land in the wrong one.
        async with self._lock:
            self._active, self._verdict, self._effects = policy, None, None
            step = self.recorder.start_step(name)
            extra: dict[str, Any] = {}
            error = None
            try:
                await self._guard_writes(await self._ensure())
                extra = await work() or {}
                if settle:
                    await self._until_quiet(step.start, SETTLE_SECONDS)
            except (DriverError, chrome.ChromeError, PlaywrightError) as e:
                error = _message(e)
            if self._verdict is not None:
                extra["verdict"] = self._verdict.decision
            if gated and policy.dry_run:
                extra["dry_run"] = True
            if self._effects is not None:
                extra["no_effect"] = await self._no_effect(self._effects, step)
            self._active = self.policy
            await self.recorder.flush()
            self.recorder.end_step()
            return (await self._report(name, step, error)) | extra

    async def _gated(
        self,
        doing: str,
        subject: gate.Target,
        target: Locator | None,
        action: Callable[[], Awaitable[Any]],
    ) -> dict[str, Any]:
        """Ask the gate, then act, refuse, or in a dry run only say what would happen."""
        if target is not None:
            await self._highlight(target)
        policy = self._active
        if policy.dry_run:
            self._verdict = gate.check(policy, subject)
            if self._verdict.decision == "deny":
                raise DriverError(self._verdict.reason)
            if self._verdict.decision == "allow":
                return {"would_do": redact_text(doing)}
            return {"would_ask": redact_text(self._verdict.reason)}
        self._verdict = gate.decide(policy, subject)
        if self._verdict.decision != "allow":
            raise DriverError(self._verdict.reason)
        self._effects = await self._watch_effects()
        await action()
        return {}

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
        blocked = [b for b in self._blocked if step.contains(b.time)]
        if blocked:
            result["blocked_requests"] = [{"method": b.method, "url": b.url} for b in blocked]
        if error is not None:
            result["error"] = error
        return result

    def _hold_lock(self) -> None:
        if self._acting is not None:
            return
        self.profile.mkdir(parents=True, exist_ok=True)
        handle = (self.profile / LOCK_FILE).open("a")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            raise DriverError(
                f"another voiceqa session is driving the test browser ({self.profile}): "
                "end that session first, one run drives the browser at a time"
            ) from None
        self._acting = handle

    async def _guard_writes(self, context: BrowserContext) -> None:
        if self._active.writes == "observe" and self._routed is not context:
            await context.route("**/*", self._on_route)
            self._routed = context

    async def _on_route(self, route: Route) -> None:
        request = route.request
        try:
            if self._active.blocks(request.method, request.url):
                self._blocked.append(_Blocked(time.time(), request.method, redact_url(request.url)))
                await route.abort("blockedbyclient")
            else:
                await route.fallback()
        except PlaywrightError:
            pass  # the page went away while the request was held

    async def _watch_effects(self) -> _Watch | None:
        page = await self._page()
        try:
            await page.evaluate(_WATCH)
        except PlaywrightError:
            return None  # cannot tell, so no_effect is left out
        return _Watch(page, page.url, len(page.context.pages))

    async def _no_effect(self, watch: _Watch, step: Step) -> bool:
        """True when the action caused no navigation, DOM change, input, request or new tab."""
        try:
            changes = await watch.page.evaluate(_UNWATCH)
        except PlaywrightError:
            return False  # the tab closed or moved on
        if changes is None or changes or watch.page.url != watch.url:
            return False
        if len(watch.page.context.pages) != watch.tabs:
            return False
        await self.recorder.flush()
        requests = self.recorder.between(step.start).calls
        return not requests and not any(b.time >= step.start for b in self._blocked)

    async def _ensure(self) -> BrowserContext:
        self._hold_lock()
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

    async def _locate(self, ref: str) -> tuple[Locator, tuple[str, str]]:
        """The element behind `ref`, checked to still have the role and name it was read with."""
        if not _REF.fullmatch(ref):
            raise DriverError(f"{ref!r} is not an element ref like e12: take a new snapshot")
        stale = DriverError(f"ref {ref} is stale: the page changed, take a new snapshot")
        page = self._ref_page
        was = self._elements.get(ref)
        if was is None or page is None or page.is_closed():
            raise stale
        # Reading the page again is what makes Playwright move a ref whose role or name changed.
        now = _elements(await page.aria_snapshot(mode="ai", timeout=ACTION_TIMEOUT_MS)).get(ref)
        if now is not None and now != was:
            raise DriverError(
                f"ref {ref} is stale: it was {_describe(was)} and is now {_describe(now)}, "
                "take a new snapshot"
            )
        target = page.get_by_ref(ref)
        try:
            found = await target.count()
        except PlaywrightError:
            found = 0
        if now is None or found != 1:
            raise stale
        return target, was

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
        self._elements = {}
        self._ref_page = None
