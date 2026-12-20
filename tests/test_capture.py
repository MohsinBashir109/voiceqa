import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote, quote_plus

import pytest
from playwright.async_api import BrowserContext, ConsoleMessage, Page, Request, WebError
from playwright.async_api import Error as PlaywrightError

from voiceqa.capture import (
    MAX_BODY_BYTES,
    ConsoleEntry,
    NetworkCall,
    PageError,
    Recorder,
    Screenshot,
    Step,
)
from voiceqa.redact import REDACTED, forget_secrets, remember_secrets


def call(at: float, url: str = "http://127.0.0.1/api/x") -> NetworkCall:
    return NetworkCall(0, at, "GET", url, "fetch", 1, {})


def test_start_step_closes_the_open_one() -> None:
    rec = Recorder()
    first = rec.start_step("open cart", at=10.0)
    second = rec.start_step("pay", at=20.0)
    rec.end_step(at=30.0)
    rec.end_step(at=99.0)  # nothing open: no-op
    assert first == Step("open cart", 10.0, 20.0)
    assert second == Step("pay", 20.0, 30.0)


def test_events_group_by_the_step_they_began_in() -> None:
    rec = Recorder()
    rec.calls += [call(5.0, "/before"), call(10.0, "/a"), call(19.9, "/a2"), call(20.0, "/b")]
    rec.console.append(ConsoleEntry(25.0, 1, "error", "boom", "app.js:3"))
    rec.errors.append(PageError(40.0, 1, "late", ""))
    rec.screenshots.append(Screenshot(12.0, 1, "/tmp/s.png", "http://127.0.0.1/"))
    rec.start_step("a", at=10.0)
    rec.start_step("b", at=20.0)
    rec.end_step(at=30.0)

    summary = rec.summary()
    json.dumps(summary)
    assert [(c["url"], c["step"]) for c in summary["calls"]] == [
        ("/before", None),
        ("/a", "a"),
        ("/a2", "a"),
        ("/b", "b"),
    ]
    assert summary["console"][0]["step"] == "b"
    assert summary["errors"][0]["step"] is None
    assert summary["screenshots"][0]["step"] == "a"
    assert summary["steps"] == [
        {"name": "a", "start": 10.0, "end": 20.0},
        {"name": "b", "start": 20.0, "end": 30.0},
    ]


def test_between_is_a_window_another_agent_can_name() -> None:
    rec = Recorder()
    rec.calls += [call(1.0, "/1"), call(2.0, "/2"), call(3.0, "/3")]
    assert [c.url for c in rec.between(1.5, 3.0).calls] == ["/2"]
    assert [c.url for c in rec.between(2.0).calls] == ["/2", "/3"]


def test_open_step_runs_to_now() -> None:
    rec = Recorder()
    rec.start_step("typing", at=1.0)
    rec.calls.append(call(1e12))
    assert rec.summary()["calls"][0]["step"] == "typing"


@dataclass
class FakeResponse:
    status: int
    headers: dict[str, str]
    body_bytes: bytes = b""
    body_fails: bool = False

    async def all_headers(self) -> dict[str, str]:
        return self.headers

    async def body(self) -> bytes:
        if self.body_fails:
            raise PlaywrightError(
                "Protocol error (Network.getResponseBody): No resource with given identifier\nlog"
            )
        return self.body_bytes


@dataclass(eq=False)
class FakeRequest:
    url: str
    method: str = "GET"
    resource_type: str = "fetch"
    headers: dict[str, str] = field(default_factory=dict)
    post_data_buffer: bytes | None = None
    reply: FakeResponse | None = None
    failure: str | None = None

    @property
    def frame(self) -> Any:
        raise PlaywrightError("Service Worker requests do not have an associated frame.")

    async def response(self) -> FakeResponse | None:
        return self.reply

    async def all_headers(self) -> dict[str, str]:
        return {**self.headers, "cookie": "sid=1"}


def as_request(fake: FakeRequest) -> Request:
    return cast(Request, fake)


async def test_request_and_response_are_recorded_redacted() -> None:
    seen: list[NetworkCall] = []
    rec = Recorder(on_call=seen.append)
    fake = FakeRequest(
        "http://127.0.0.1/api/login?token=t",
        method="POST",
        headers={"content-type": "application/json", "authorization": "Bearer abcdefghijk"},
        post_data_buffer=b'{"user": "ann", "password": "pw"}',
        reply=FakeResponse(
            200,
            {"content-type": "application/json", "set-cookie": "sid=2"},
            b'{"ok": true, "access_token": "t"}',
        ),
    )
    rec._on_request(as_request(fake))
    await rec._on_finished(as_request(fake))

    [recorded] = rec.calls
    assert seen == [recorded]
    assert recorded.url == f"http://127.0.0.1/api/login?token={REDACTED}"
    assert recorded.tab is None
    assert recorded.is_api
    assert recorded.status == 200
    assert recorded.request_headers["authorization"] == REDACTED
    assert recorded.request_headers["cookie"] == REDACTED
    assert recorded.response_headers["set-cookie"] == REDACTED
    assert recorded.request_body == {"user": "ann", "password": REDACTED}
    assert recorded.response_body == {"ok": True, "access_token": REDACTED}
    assert recorded.finished is not None


async def test_a_body_lost_to_navigation_is_noted_not_raised() -> None:
    rec = Recorder()
    fake = FakeRequest(
        "http://127.0.0.1/api/slow",
        reply=FakeResponse(200, {"content-type": "application/json"}, body_fails=True),
    )
    rec._on_request(as_request(fake))
    await rec._on_finished(as_request(fake))
    [recorded] = rec.calls
    assert recorded.status == 200
    assert recorded.response_body is None
    assert recorded.body_error == (
        "Protocol error (Network.getResponseBody): No resource with given identifier"
    )


async def test_bodies_that_are_not_json_or_too_big_are_skipped() -> None:
    rec = Recorder()
    big = FakeRequest(
        "http://127.0.0.1/api/big",
        reply=FakeResponse(
            200, {"content-type": "application/json"}, b"[" + b"1," * MAX_BODY_BYTES
        ),
    )
    page = FakeRequest(
        "http://127.0.0.1/",
        resource_type="document",
        post_data_buffer=b"a=1",
        headers={"content-type": "application/x-www-form-urlencoded"},
        reply=FakeResponse(200, {"content-type": "text/html"}, b"<html>"),
    )
    broken = FakeRequest(
        "http://127.0.0.1/api/broken",
        reply=FakeResponse(500, {"content-type": "application/json"}, b"{oops"),
    )
    for fake in (big, page, broken):
        rec._on_request(as_request(fake))
        await rec._on_finished(as_request(fake))
    assert [(c.status, c.request_body, c.response_body) for c in rec.calls] == [
        (200, None, None),
        (200, None, None),
        (500, None, None),
    ]
    assert not rec.calls[1].is_api


async def test_failed_and_unknown_requests() -> None:
    seen: list[NetworkCall] = []
    rec = Recorder(on_call=seen.append)
    failed = FakeRequest("http://127.0.0.1/api/x", failure="net::ERR_ABORTED")
    rec._on_request(as_request(failed))
    rec._on_failed(as_request(failed))
    no_reply = FakeRequest("http://127.0.0.1/api/y")
    rec._on_request(as_request(no_reply))
    await rec._on_finished(as_request(no_reply))
    # Requests that began before attaching are ignored, not errors.
    rec._on_failed(as_request(FakeRequest("http://127.0.0.1/early")))
    await rec._on_finished(as_request(FakeRequest("http://127.0.0.1/early")))
    assert [(c.url, c.failure, c.status) for c in seen] == [
        ("http://127.0.0.1/api/x", "net::ERR_ABORTED", None),
        ("http://127.0.0.1/api/y", None, None),
    ]


@dataclass
class FakeConsole:
    type: str
    text: str
    location: dict[str, Any]
    page: Any = None


@dataclass
class FakeJsError:
    message: str
    stack: str | None


@dataclass
class FakeWebError:
    error: FakeJsError
    page: Any = None


def test_console_and_page_errors_are_redacted() -> None:
    rec = Recorder()
    page = cast(Page, object())
    message = FakeConsole(
        "error",
        "login failed for Bearer abcdefghijk",
        {"url": "http://127.0.0.1/app.js?key=k", "lineNumber": 7},
        page,
    )
    rec._on_console(cast(ConsoleMessage, message))
    rec._on_console(cast(ConsoleMessage, FakeConsole("log", "hi", {})))
    rec._on_weberror(cast(WebError, FakeWebError(FakeJsError("kaboom", None), page)))
    assert rec.console[0].text == f"login failed for Bearer {REDACTED}"
    assert rec.console[0].source == f"http://127.0.0.1/app.js?key={REDACTED}:7"
    assert rec.console[0].tab == 1
    assert (rec.console[1].tab, rec.console[1].source) == (None, ":0")
    assert (rec.errors[0].message, rec.errors[0].stack, rec.errors[0].tab) == ("kaboom", "", 1)


async def test_not_attached() -> None:
    rec = Recorder()
    with pytest.raises(RuntimeError, match="not attached"):
        await rec.active_page()
    await rec.flush()
    await rec.close()


@dataclass(eq=False)
class FakeCdp:
    sent: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    async def send(self, method: str, params: dict[str, Any]) -> None:
        self.sent.append((method, params))


@dataclass(eq=False)
class FakePage:
    visibility: str = "visible"
    url: str = "http://127.0.0.1/?token=t"
    cdp: FakeCdp | None = field(default_factory=FakeCdp)

    @property
    def context(self) -> "FakePage":
        return self

    async def new_cdp_session(self, page: "FakePage") -> FakeCdp:
        if self.cdp is None:
            raise PlaywrightError("Target page, context or browser has been closed")
        return self.cdp

    async def evaluate(self, expression: str) -> str:
        if self.visibility == "navigating":
            raise PlaywrightError("Execution context was destroyed")
        return self.visibility

    async def screenshot(self, path: Path, mask: Any = ()) -> None:
        path.write_bytes(b"\x89PNG")


@dataclass
class FakeContext:
    pages: list[FakePage]


def attached(*pages: FakePage) -> Recorder:
    rec = Recorder()
    rec._context = cast(BrowserContext, FakeContext(list(pages)))
    return rec


async def test_active_page_is_the_visible_tab() -> None:
    shown, hidden, busy = FakePage(), FakePage("hidden"), FakePage("navigating")
    assert await attached(shown, hidden, busy).active_page() is cast(Page, shown)
    assert await attached(hidden, busy).active_page() is cast(Page, busy)
    with pytest.raises(RuntimeError, match="no open tab"):
        await attached().active_page()


async def test_screenshot_is_recorded(tmp_path: Path) -> None:
    rec = attached(FakePage("hidden"), FakePage())
    shot = await rec.screenshot(tmp_path / "s.png")
    assert rec.screenshots == [shot]
    assert (shot.tab, shot.page_url) == (1, f"http://127.0.0.1/?token={REDACTED}")
    assert (tmp_path / "s.png").read_bytes() == b"\x89PNG"


async def test_keep_bodies_asks_chrome_and_tolerates_closed_tabs() -> None:
    rec = Recorder()
    page = FakePage()
    rec._spawn(rec._keep_bodies(cast(Page, page)))
    rec._spawn(rec._keep_bodies(cast(Page, FakePage(cdp=None))))
    await rec.flush()
    assert page.cdp is not None
    assert [method for method, _ in page.cdp.sent] == ["Network.configureDurableMessages"]


PLANTED = "Pl4nted-s3cret!"


@pytest.fixture
def planted() -> Iterator[str]:
    remember_secrets([PLANTED])
    yield PLANTED
    forget_secrets()


async def test_remembered_values_never_reach_a_recorded_call(planted: str) -> None:
    encoded = quote(planted, safe="")
    rec = Recorder()
    login = FakeRequest(
        f"http://127.0.0.1/api/login/{encoded}?q={quote_plus(planted)}&page=2",
        method="POST",
        headers={"content-type": "application/json", "x-note": planted},
        post_data_buffer=json.dumps({"user": "ann", "note": planted, "enc": encoded}).encode(),
        reply=FakeResponse(
            200, {"content-type": "application/json"}, b'{"echo": "%s"}' % encoded.encode()
        ),
    )
    form = FakeRequest(
        "http://127.0.0.1/login",
        method="POST",
        resource_type="document",
        headers={"content-type": "application/x-www-form-urlencoded"},
        post_data_buffer=f"user=ann&pw={quote_plus(planted)}".encode(),
    )
    failed = FakeRequest("http://127.0.0.1/api/x", failure=f"net::ERR at {planted}")
    for fake in (login, form):
        rec._on_request(as_request(fake))
        await rec._on_finished(as_request(fake))
    rec._on_request(as_request(failed))
    rec._on_failed(as_request(failed))

    text = json.dumps(rec.summary())
    for form_of_value in (planted, encoded, quote_plus(planted)):
        assert form_of_value not in text
    assert rec.calls[0].request_body == {"user": "ann", "note": REDACTED, "enc": REDACTED}
    assert rec.calls[1].request_body is None  # form bodies are never kept
    assert rec.calls[2].failure == f"net::ERR at {REDACTED}"


def test_remembered_values_never_reach_console_or_page_errors(planted: str) -> None:
    rec = Recorder()
    rec._on_console(
        cast(
            ConsoleMessage,
            FakeConsole("error", f"login {planted}", {"url": f"http://h/a.js?v={planted}"}),
        )
    )
    error = FakeJsError(f"bad {quote(planted)}", f"at {json.dumps(planted)}")
    rec._on_weberror(cast(WebError, FakeWebError(error)))
    assert planted not in json.dumps(rec.summary())
    assert rec.console[0].text == f"login {REDACTED}"
    assert rec.errors[0].message == f"bad {REDACTED}"
