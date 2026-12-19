"""UI and navigation checks: routes, dead links and controls, spinners, errors, layout, axe.

Works on a Playwright `Page` the caller owns and only navigates it with GET (goto, back,
forward, reload); it never clicks. Every failure keeps a screenshot, password fields masked,
in the run's screenshots/ folder through `Run.add_screenshot`. Needs the `browser` extra.
"""

import asyncio
import os
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from importlib.resources import files
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from playwright.async_api import ConsoleMessage, Frame, Page, Request, Response
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from voiceqa import gate
from voiceqa.checks import Finding
from voiceqa.redact import redact_text, redact_url
from voiceqa.store import Run

CHECK = "ui"
WIDTHS = (375, 768, 1280)
BUSY_SELECTORS = (
    "[aria-busy=true]",
    "[role=progressbar]",
    ".spinner",
    ".loading",
    "[id*=spinner]",
    "[data-testid*=spinner]",
)
MAX_ROUTES = 30
MAX_HOPS = 10
NAV_TIMEOUT_MS = 15_000
SETTLE_SECONDS = 5.0
QUIET_SECONDS = 0.3
SPINNER_SECONDS = 10.0
MAX_SOURCE_BYTES = 1_000_000
MAX_SOURCE_FILES = 5_000

REACT_ERROR = re.compile(r"Minified React error|The above error occurred in the", re.I)
NOT_FOUND = re.compile(r"\b(?:404|not found)\b", re.I)
_SIGN_OUT = re.compile(r"\b(?:log\s*-?\s*out|sign\s*-?\s*out)\b", re.I)
_FILE_LINK = re.compile(
    r"\.(?:pdf|zip|gz|csv|xlsx?|docx?|pptx?|png|jpe?g|gif|svg|mp[34]|webm)$", re.I
)
_ROUTE_PATH = re.compile(r"""\bpath\s*[:=]\s*\{?\s*(["'`])([^"'`\n]*)\1""")
_ROUTER_HINT = re.compile(r"react-router|createBrowserRouter|createHashRouter|<Route\b|useRoutes")
_NOT_A_ROUTE = re.compile(r"\s|\\|\.(?:[cm]?[jt]sx?|json|css|svg|png|html?)$")
_SOURCE_SUFFIXES = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs"})
_SKIP_DIRS = frozenset({"node_modules", "dist", "build", "coverage", "out"})
# Streams never finish, so counting them would keep the page from ever looking settled.
_STREAMING = frozenset({"eventsource", "websocket"})
_AXE = files("voiceqa").joinpath("vendor/axe.min.js")

_DESCRIBE = r"""el => {
  const id = el.id ? `#${el.id}` : '';
  const cls = typeof el.className === 'string' && el.className.trim()
    ? '.' + el.className.trim().split(/\s+/).slice(0, 2).join('.') : '';
  const text = (el.innerText || '').trim().slice(0, 40);
  return el.tagName.toLowerCase() + id + cls + (text ? ` "${text}"` : '');
}"""
_LINKS = r"""() => [...document.querySelectorAll('a[href], area[href]')]
  .filter(a => !a.hasAttribute('download'))
  .map(a => ({
    href: a.href,
    raw: a.getAttribute('href').trim(),
    text: (a.innerText || a.getAttribute('aria-label') || a.title || '').trim().slice(0, 100),
  }))"""
_SCREEN = r"""() => {
  const body = document.body;
  const text = body ? body.innerText.trim() : '';
  const heading = document.querySelector('h1, h2, [role=heading]');
  const next = [...document.querySelectorAll('nextjs-portal')]
    .some(p => p.shadowRoot && p.shadowRoot.querySelector('[data-nextjs-dialog]'));
  return {
    title: document.title,
    heading: heading ? heading.innerText.trim().slice(0, 200) : '',
    blank: text.length === 0,
    media: !!(body && body.querySelector('img, svg, canvas, video, iframe, object, embed')),
    react: /Minified React error/.test(text),
    overlay: next || !!document.querySelector(
      'vite-error-overlay, #webpack-dev-server-client-overlay'),
  };
}"""
_INVALID_SELECTORS = """sels => sels.filter(s => {
  try { document.querySelector(s); return false; } catch { return true; }
})"""
_BUSY = (
    "sels => { const describe = "
    + _DESCRIBE
    + """; const found = [];
  for (const s of sels) for (const el of document.querySelectorAll(s))
    if (el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}))
      found.push(describe(el));
  return [...new Set(found)]; }"""
)
_OVERFLOW = (
    "() => { const describe = "
    + _DESCRIBE
    + """; const root = document.documentElement;
  const width = root.clientWidth;
  if (root.scrollWidth <= width + 1) return null;
  let widest = null, right = width + 1;
  // On a tie the later element wins: it is the deeper one that pushes its parents out.
  for (const el of document.body.querySelectorAll('*')) {
    const r = el.getBoundingClientRect().right;
    if (r >= right) { right = r; widest = el; }
  }
  return {scroll_width: root.scrollWidth, width, widest: widest && describe(widest)}; }"""
)
_HIDE_PASSWORDS = "input[type=password] { visibility: hidden !important; }"
_NEXT_FRAME = "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
_RUN_AXE = """() => axe.run(document, {resultTypes: ['violations']})
  .then(r => r.violations.map(v => ({
  id: v.id, impact: v.impact, help: v.help, count: v.nodes.length,
  targets: v.nodes.slice(0, 5).map(n => n.target.join(' ')),
})))"""


@dataclass(frozen=True)
class Route:
    """A URL to check; `text` and `source` name the link it was found through, if any."""

    url: str
    text: str = ""
    source: str = ""


@dataclass(frozen=True)
class Crawl:
    routes: list[Route]
    findings: list[Finding]


@dataclass
class Load:
    """What one navigation did: its status, error, main-frame navigations and page errors."""

    status: int | None = None
    error: str | None = None
    hops: int = 0
    errors: list[str] = field(default_factory=list)


def routes_from_source(text: str) -> list[str]:
    """Route paths written as `path="..."` or `path: "..."`, in order, without duplicates."""
    found = (m.group(2).strip() for m in _ROUTE_PATH.finditer(text))
    return list(dict.fromkeys(p for p in found if _looks_like_route(p)))


def routes_in_project(root: Path) -> list[str]:
    """Best-effort React Router paths from the project's source files that use a router."""
    paths: list[str] = []
    seen = 0
    for folder, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not d.startswith("."))
        for name in sorted(names):
            source = Path(folder) / name
            if source.suffix not in _SOURCE_SUFFIXES or source.is_symlink():
                continue
            seen += 1
            if seen > MAX_SOURCE_FILES:
                return list(dict.fromkeys(paths))
            try:
                if source.stat().st_size > MAX_SOURCE_BYTES:
                    continue
                text = source.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if _ROUTER_HINT.search(text):
                paths += routes_from_source(text)
    return list(dict.fromkeys(paths))


def route_urls(start_url: str, paths: Iterable[str]) -> list[str]:
    """Visitable URLs for static paths: absolute ones without params, hash-routed like the start."""
    parts = urlsplit(start_url)
    prefix = "#!" if parts.fragment.startswith("!/") else "#"
    hashed = parts.fragment.startswith(("/", "!/"))
    base = f"{parts.scheme}://{parts.netloc}"
    urls = []
    for path in paths:
        if not path.startswith("/") or ":" in path or "*" in path:
            continue
        urls.append(f"{base}{parts.path or '/'}{prefix}{path}" if hashed else f"{base}{path}")
    return list(dict.fromkeys(urls))


def route_key(url: str) -> str:
    """One key per screen: in-page anchors are dropped, hash routes (#/... or #!/...) kept."""
    parts = urlsplit(url)
    key = f"{parts.scheme}://{parts.netloc}{parts.path or '/'}"
    if parts.query:
        key += f"?{parts.query}"
    if parts.fragment.startswith(("/", "!/")):
        key += f"#{parts.fragment}"
    return key


def dead_controls(steps: Iterable[Mapping[str, Any]]) -> list[Finding]:
    """A finding for each driver step that reported `no_effect`: no request and no page change."""
    return [
        Finding(
            CHECK,
            "fail",
            f"dead control: {step.get('action', 'an action')}{_on(step)} changed nothing",
            expected="a request, a page change or a navigation",
            actual="no request and no page change",
            evidence=tuple(step.get("evidence") or ()),
        )
        for step in steps
        if step.get("no_effect") is True
    ]


def framework_errors(steps: Iterable[Mapping[str, Any]]) -> list[Finding]:
    """A finding for each driver step with uncaught page errors or React errors in the console."""
    findings = []
    for step in steps:
        console = [c for c in step.get("console_errors") or () if REACT_ERROR.search(str(c))]
        errors = [str(e) for e in step.get("page_errors") or ()] + [str(c) for c in console]
        if errors:
            findings.append(
                Finding(
                    CHECK,
                    "fail",
                    f"page error after {step.get('action', 'an action')}{_on(step)}: {errors[0]}",
                    expected="no page errors",
                    actual=errors,
                    evidence=tuple(step.get("evidence") or ()),
                )
            )
    return findings


def load_problem(load: Load) -> str | None:
    """Why a navigation failed, as a phrase that follows the URL, or None."""
    if load.hops > MAX_HOPS:
        return f"is a redirect loop ({load.hops} navigations)"
    if load.error is not None:
        if "ERR_TOO_MANY_REDIRECTS" in load.error:
            return "is a redirect loop (too many redirects)"
        return f"fails to load: {load.error}"
    if load.status is not None and load.status >= 400:
        return f"returns HTTP {load.status}"
    return None


def screen_problem(state: Mapping[str, Any]) -> str | None:
    """Why a loaded page is broken (error overlay, React error, blank, not found), or None."""
    if state.get("overlay"):
        return "shows the framework's error overlay"
    if state.get("react"):
        return "shows a React error"
    if state.get("blank") and not state.get("media"):
        return "is blank"
    for text in (str(state.get("heading", "")), str(state.get("title", ""))):
        if NOT_FOUND.search(text):
            return f'says "{redact_text(text[:80])}"'
    return None


async def discover_routes(page: Page, start_url: str, *, limit: int = MAX_ROUTES) -> Crawl:
    """Crawl same-origin links from `start_url` until `limit` routes are known.

    Sign-out and destructive-sounding links are not followed: a GET can still log the person out.
    Links that go nowhere (`#`, empty, `javascript:`) come back as warnings.
    """
    start = Route(start_url)
    routes = {route_key(start_url): start}
    findings: list[Finding] = []
    nowhere: set[tuple[str, str]] = set()
    queue = [start_url]
    while queue:
        url = queue.pop(0)
        load = await _load(page, partial(page.goto, url, timeout=NAV_TIMEOUT_MS))
        if load_problem(load) is not None or not _same_origin(page.url, start_url):
            continue
        here = page.url
        try:
            links = await page.evaluate(_LINKS)
        except PlaywrightError:
            continue  # it navigated away while being read
        for link in links:
            href, raw, text = str(link["href"]), str(link["raw"]), str(link["text"])
            if raw in ("", "#") or raw.lower().startswith("javascript:"):
                if (here, text) not in nowhere:
                    nowhere.add((here, text))
                    findings.append(
                        Finding(
                            CHECK,
                            "warn",
                            f'link "{redact_text(text)}" on {redact_url(here)} goes nowhere',
                            expected="a target route",
                            actual=redact_text(raw) or "no target",
                        )
                    )
                continue
            if not _same_origin(href, start_url) or _FILE_LINK.search(urlsplit(href).path):
                continue
            if _SIGN_OUT.search(f"{text} {href}") or gate.risky_word(gate.Target("link", text)):
                continue
            key = route_key(href)
            if key in routes or len(routes) >= limit:
                continue
            routes[key] = Route(href, text, here)
            queue.append(href)
    return Crawl(list(routes.values()), findings)


async def check_route(
    page: Page, route: Route, run: Run, previous: str | None = None
) -> tuple[list[Finding], bool]:
    """Load, page errors, landing, Back to `previous`, refresh. True when the route loaded."""
    url = redact_url(route.url)
    load = await _load(page, partial(page.goto, route.url, timeout=NAV_TIMEOUT_MS))
    problem = load_problem(load) or screen_problem(await _screen(page))
    if problem is not None:
        if route.source:
            where = f'dead link "{redact_text(route.text)}" on {redact_url(route.source)}: '
        else:
            where = "route "
        return [
            await _fail(page, run, f"{where}{url} {problem}", "a working screen", problem)
        ], False

    findings = []
    if load.errors:
        findings.append(
            await _fail(page, run, f"page error on {url}: {load.errors[0]}", "none", load.errors)
        )
    landed = page.url
    if route_key(landed) != route_key(route.url):
        findings.append(
            Finding(
                CHECK,
                "warn",
                f"route {url} lands on {redact_url(landed)}",
                expected=url,
                actual=redact_url(landed),
            )
        )
    if previous is not None:
        await _load(page, page.go_back)
        if route_key(page.url) != route_key(previous):
            message = f"Back from {redact_url(landed)} goes to {redact_url(page.url)}"
            findings.append(
                await _fail(page, run, message, redact_url(previous), redact_url(page.url))
            )
        await _load(page, page.go_forward)
        if route_key(page.url) != route_key(landed):
            await _load(page, partial(page.goto, landed, timeout=NAV_TIMEOUT_MS))

    reload = await _load(page, page.reload)
    problem = load_problem(reload)
    if problem is None and route_key(page.url) != route_key(landed):
        problem = f"moves to {redact_url(page.url)}"
    problem = problem or screen_problem(await _screen(page))
    if problem is not None:
        message = f"refresh on {redact_url(landed)} {problem}"
        findings.append(await _fail(page, run, message, "the same screen again", problem))
    elif reload.errors:
        message = f"page error on {redact_url(landed)} after refresh: {reload.errors[0]}"
        findings.append(await _fail(page, run, message, "none", reload.errors))
    return findings, True


async def stuck_spinners(
    page: Page,
    run: Run,
    *,
    selectors: Sequence[str] = BUSY_SELECTORS,
    seconds: float = SPINNER_SECONDS,
) -> list[Finding]:
    """A finding when a busy indicator is still visible after `seconds`."""
    sels = list(selectors)
    invalid = await page.evaluate(_INVALID_SELECTORS, sels)
    if invalid:
        raise ValueError(f"not valid CSS selectors: {', '.join(invalid)}")
    try:
        await page.wait_for_function(
            f"sels => ({_BUSY})(sels).length === 0", arg=sels, timeout=seconds * 1000
        )
        return []
    except PlaywrightTimeoutError:
        busy = await page.evaluate(_BUSY, sels)
    if not busy:
        return []  # it cleared just as the wait ran out
    message = f"spinner still showing after {seconds:g}s on {redact_url(page.url)}: {busy[0]}"
    return [await _fail(page, run, message, "no busy indicator", busy)]


async def layout_overflow(page: Page, run: Run, widths: Sequence[int] = WIDTHS) -> list[Finding]:
    """A finding for each width where the page scrolls sideways; the viewport is put back."""
    original = page.viewport_size
    height = original["height"] if original else 800
    findings = []
    try:
        for width in widths:
            await page.set_viewport_size({"width": width, "height": height})
            await page.evaluate(_NEXT_FRAME)
            over = await page.evaluate(_OVERFLOW)
            if over:
                message = (
                    f"page is {over['scroll_width']}px wide at {width}px on "
                    f"{redact_url(page.url)}, widest: {over['widest']}"
                )
                findings.append(await _fail(page, run, message, f"{width}px or less", over))
    finally:
        if original:
            await page.set_viewport_size(original)
    return findings


async def accessibility(page: Page) -> list[Finding]:
    """axe-core violations on the current page, one warning per rule."""
    if not await page.evaluate("() => typeof window.axe === 'object'"):
        await page.evaluate(_AXE.read_text(encoding="utf-8"))
    violations = await page.evaluate(_RUN_AXE)
    url = redact_url(page.url)
    return [
        Finding(
            CHECK,
            "warn",
            f"accessibility: {v['id']} ({v['impact']}) on {url}: {v['help']}, "
            f"{v['count']} element{'s' if v['count'] != 1 else ''}",
            expected="no axe-core violations",
            actual=v["targets"],
        )
        for v in violations
    ]


async def attach_screenshot(page: Page, run: Run, finding: Finding) -> Finding:
    """The finding with a screenshot of the page added to its evidence."""
    shot = await _shot(page, run, finding.message)
    return replace(finding, evidence=(*finding.evidence, *shot))


async def check_ui(
    page: Page,
    start_url: str,
    run: Run,
    *,
    routes: Sequence[str] = (),
    limit: int = MAX_ROUTES,
    busy_selectors: Sequence[str] = BUSY_SELECTORS,
    spinner_seconds: float = SPINNER_SECONDS,
    widths: Sequence[int] = WIDTHS,
    axe: bool = True,
) -> list[Finding]:
    """Crawl from `start_url`, add the static `routes`, and check every route.

    A route with no failure or warning gets one pass finding.
    """
    crawl = await discover_routes(page, start_url, limit=limit)
    known = {route_key(r.url) for r in crawl.routes}
    extra = [
        Route(u)
        for u in dict.fromkeys(routes)
        if _same_origin(u, start_url) and route_key(u) not in known
    ]
    findings = list(crawl.findings)
    await page.goto("about:blank")
    previous = None
    for route in [*crawl.routes, *extra]:
        found, loaded = await check_route(page, route, run, previous)
        if loaded:
            found += await stuck_spinners(
                page, run, selectors=busy_selectors, seconds=spinner_seconds
            )
            found += await layout_overflow(page, run, widths)
            if axe:
                found += await accessibility(page)
        findings += found or [
            Finding(CHECK, "pass", f"route {redact_url(route.url)} loads, refreshes and fits")
        ]
        if not loaded:
            # A broken page may keep navigating; leave it so it cannot disturb the next route.
            await _load(page, partial(page.goto, "about:blank"))
        previous = page.url
    return findings


def _looks_like_route(path: str) -> bool:
    return (
        bool(path)
        and not path.startswith((".", "~", "http:", "https:"))
        and not (_NOT_A_ROUTE.search(path))
    )


def _on(step: Mapping[str, Any]) -> str:
    return f" on {redact_url(str(step['url']))}" if step.get("url") else ""


def _same_origin(url: str, other: str) -> bool:
    a, b = urlsplit(url), urlsplit(other)
    return a.scheme in ("http", "https") and (a.scheme, a.netloc) == (b.scheme, b.netloc)


async def _shot(page: Page, run: Run, name: str) -> tuple[str, ...]:
    # A style, not a mask: masks are evaluated in the page and fail on one that keeps navigating,
    # and a shot taken mid-navigation can stall, so a few short tries.
    for _ in range(5):
        try:
            image = await page.screenshot(style=_HIDE_PASSWORDS, timeout=1500)
        except PlaywrightError:
            continue
        return (run.add_screenshot(image, name[:60]),)
    return ()  # the page went away: the finding stands without a picture


async def _fail(page: Page, run: Run, message: str, expected: Any, actual: Any) -> Finding:
    evidence = await _shot(page, run, message)
    return Finding(CHECK, "fail", message, expected=expected, actual=actual, evidence=evidence)


async def _screen(page: Page) -> dict[str, Any]:
    try:
        state: dict[str, Any] = await page.evaluate(_SCREEN)
    except PlaywrightError:
        return {}  # still navigating: the load result says what went wrong
    return state


async def _load(page: Page, go: Callable[[], Awaitable[Response | None]]) -> Load:
    """Run one navigation, then wait until no request is open for QUIET_SECONDS."""
    load = Load()
    pending: set[Request] = set()
    main = page.main_frame

    def navigated(frame: Frame) -> None:
        if frame == main:
            load.hops += 1

    def started(request: Request) -> None:
        if request.resource_type not in _STREAMING:
            pending.add(request)

    def done(request: Request) -> None:
        pending.discard(request)

    def page_error(error: PlaywrightError) -> None:
        load.errors.append(redact_text(error.message))

    def console(message: ConsoleMessage) -> None:
        if message.type == "error" and REACT_ERROR.search(message.text):
            load.errors.append(redact_text(message.text))

    page.on("framenavigated", navigated)
    page.on("request", started)
    page.on("requestfinished", done)
    page.on("requestfailed", done)
    page.on("pageerror", page_error)
    page.on("console", console)
    try:
        try:
            response = await go()
            load.status = response.status if response is not None else None
        except PlaywrightError as e:
            load.error = redact_text(e.message.splitlines()[0] if e.message else str(e))
        deadline = time.monotonic() + SETTLE_SECONDS
        calm = time.monotonic()
        while time.monotonic() < deadline:
            await asyncio.sleep(0.05)
            now = time.monotonic()
            if pending:
                calm = now
            elif now - calm >= QUIET_SECONDS:
                break
    finally:
        page.remove_listener("framenavigated", navigated)
        page.remove_listener("request", started)
        page.remove_listener("requestfinished", done)
        page.remove_listener("requestfailed", done)
        page.remove_listener("pageerror", page_error)
        page.remove_listener("console", console)
    return load
