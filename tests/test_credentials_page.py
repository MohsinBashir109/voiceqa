"""The one-time credentials page: token, Host, Origin, one submit, shutdown, no value out."""

import http.client
import logging
import queue
import re
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import pytest

from voiceqa import chrome
from voiceqa.credentials import CredentialsError, Resolved
from voiceqa.credentials_page import MAX_BODY, SAVE_FIELD, Submitted, ask

FOUND_USER = "alice-user-value"
FOUND_KEY = "file-key-value"
TYPED = "typed-pw-value"


def resolved() -> Resolved:
    return Resolved(
        project="shop",
        sources={"SHOP_USER": "env", "SHOP_PW": "missing", "API_KEY": "file:/work/shop/.env"},
        missing=["SHOP_PW"],
        values={"SHOP_USER": FOUND_USER, "API_KEY": FOUND_KEY},
        pythonpath=[],
        file="/work/shop/.env",
    )


@dataclass
class Asked:
    url: str
    thread: threading.Thread
    outcome: list[Submitted | None]
    saved: list[tuple[str, str]] = field(default_factory=list)

    @property
    def port(self) -> int:
        return urlsplit(self.url).port or 0

    @property
    def path(self) -> str:
        return urlsplit(self.url).path

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def send(
        self,
        method: str,
        path: str | None = None,
        body: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], str]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        sent = {"Content-Type": "application/x-www-form-urlencoded"} if body is not None else {}
        conn.request(method, path or self.path, body=body, headers=sent | (headers or {}))
        response = conn.getresponse()
        text = response.read().decode()
        conn.close()
        return response.status, dict(response.getheaders()), text

    def post(self, fields: dict[str, str], **headers: str) -> tuple[int, dict[str, str], str]:
        return self.send("POST", body=urlencode(fields), headers=headers)

    def result(self) -> Submitted | None:
        self.thread.join(5)
        assert not self.thread.is_alive()
        return self.outcome[0]


def start(
    timeout: float = 5.0, keychain_set: Callable[[str, str, str], None] | None = None
) -> Asked:
    urls: queue.Queue[str] = queue.Queue()
    outcome: list[Submitted | None] = []
    saved: list[tuple[str, str]] = []

    def save(service: str, account: str, value: str) -> None:
        saved.append((service, account))

    def opener(url: str) -> bool:
        urls.put(url)
        return True

    def run() -> None:
        outcome.append(
            ask(resolved(), timeout=timeout, opener=opener, keychain_set=keychain_set or save)
        )

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return Asked(urls.get(timeout=5), thread, outcome, saved)


@pytest.fixture
def page() -> Iterator[Asked]:
    asked = start()
    yield asked
    if asked.thread.is_alive():
        asked.post({"SHOP_PW": TYPED})
        asked.thread.join(5)


def refused(asked: Asked) -> bool:
    try:
        asked.send("GET")
    except ConnectionRefusedError:
        return True
    return False


def test_opens_a_loopback_url_with_a_one_time_token(page: Asked) -> None:
    assert re.fullmatch(r"http://127\.0\.0\.1:\d+/[\w-]{43}", page.url)
    other = start()
    assert other.path != page.path
    other.post({"SHOP_PW": TYPED})
    other.result()


def test_the_form_names_what_was_found_and_never_a_value(page: Asked) -> None:
    status, _, text = page.send("GET")
    assert status == 200
    assert "Credentials for shop" in text
    assert "<code>SHOP_USER</code>: env" in text
    assert "<code>API_KEY</code>: file:/work/shop/.env" in text
    assert re.search(r'name="SHOP_PW" type="password" autocomplete="off" required', text)
    assert f'type="checkbox" name="{SAVE_FIELD}" value="1">' in text
    assert "checked" not in text
    assert "voiceqa:shop" in text
    assert FOUND_USER not in text
    assert FOUND_KEY not in text
    assert "—" not in text
    assert "<script" not in text


def test_every_response_carries_the_safety_headers(page: Asked) -> None:
    for method, path in (("GET", None), ("GET", "/nope"), ("PUT", None)):
        _, headers, _ = page.send(method, path)
        assert headers["Cache-Control"] == "no-store"
        assert headers["Content-Security-Policy"] == (
            "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
            "frame-ancestors 'none'"
        )
        assert headers["Referrer-Policy"] == "same-origin"
        assert headers["X-Content-Type-Options"] == "nosniff"


def test_a_wrong_or_missing_token_is_404_with_no_detail(page: Asked) -> None:
    token = page.path
    for path in ("/", "/x", token + "x", token[:-1], token + "?a=1", token + "/", "/" + "a" * 43):
        status, _, text = page.send("GET", path)
        assert (status, text) == (404, ""), path
        status, _, text = page.send("POST", path, body=urlencode({"SHOP_PW": TYPED}))
        assert (status, text) == (404, ""), path
    assert page.thread.is_alive()


def test_a_wrong_host_is_refused(page: Asked) -> None:
    for host in (f"localhost:{page.port}", "127.0.0.1", "evil.example", f"127.0.0.1:{page.port}x"):
        status, _, text = page.send("GET", headers={"Host": host})
        assert (status, text) == (403, ""), host
        status, _, _ = page.post({"SHOP_PW": TYPED}, Host=host)
        assert status == 403, host
    assert page.thread.is_alive()


def test_an_origin_from_elsewhere_is_refused(page: Asked) -> None:
    for origin in ("http://evil.example", "null", f"http://localhost:{page.port}"):
        status, _, text = page.post({"SHOP_PW": TYPED}, Origin=origin)
        assert (status, text) == (403, ""), origin
    assert page.thread.is_alive()
    status, _, _ = page.post({"SHOP_PW": TYPED}, Origin=page.origin)
    assert status == 200
    answer = page.result()
    assert answer is not None
    assert answer.values == {"SHOP_PW": TYPED}


def test_unknown_or_empty_fields_show_the_form_again(page: Asked) -> None:
    for fields in (
        {"SHOP_PW": TYPED, "SHOP_USER": "other-value"},
        {"SHOP_PW": TYPED, "EXTRA": "extra-value"},
        {"SHOP_PW": ""},
        {},
    ):
        status, _, text = page.post(fields)
        assert status == 400, fields
        assert 'name="SHOP_PW"' in text
        assert 'role="alert"' in text
        for value in fields.values():
            if value:
                assert value not in text
    status, _, text = page.send("POST", body="SHOP_PW=a&SHOP_PW=b")
    assert status == 400
    status, _, _ = page.send(
        "POST", body=urlencode({"SHOP_PW": TYPED}), headers={"Content-Type": "text/plain"}
    )
    assert status == 400
    assert page.thread.is_alive()


def test_a_body_over_the_cap_is_refused_unread(page: Asked) -> None:
    status, _, _ = page.send("POST", body="SHOP_PW=" + "a" * MAX_BODY)
    assert status == 413
    assert page.thread.is_alive()


def test_one_post_is_accepted_then_the_server_is_gone(page: Asked) -> None:
    status, _, text = page.post({"SHOP_PW": TYPED})
    assert status == 200
    assert "Saved for this run." in text
    assert "You can close this tab." in text
    assert TYPED not in text
    answer = page.result()
    assert answer == Submitted({"SHOP_PW": TYPED}, [], [])
    assert TYPED not in repr(answer)
    assert page.saved == []
    with pytest.raises(ConnectionRefusedError):
        page.post({"SHOP_PW": "second-value"})
    assert refused(page)


def test_a_timeout_returns_nothing_and_shuts_down() -> None:
    asked = start(timeout=0.2)
    assert asked.result() is None
    assert refused(asked)


def test_the_box_saves_each_value_to_the_keychain_by_name(
    caplog: pytest.LogCaptureFixture, capfd: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.DEBUG)
    asked = start()
    status, _, text = asked.post({"SHOP_PW": TYPED, SAVE_FIELD: "1"})
    assert status == 200
    assert "Saved to your Keychain: SHOP_PW." in text
    answer = asked.result()
    assert answer is not None
    assert answer.saved == ["SHOP_PW"]
    assert asked.saved == [("voiceqa:shop", "SHOP_PW")]
    out, err = capfd.readouterr()
    assert TYPED not in out + err + caplog.text


def test_a_keychain_failure_is_reported_by_name_and_the_value_still_counts(
    caplog: pytest.LogCaptureFixture, capfd: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.DEBUG)

    def fail(service: str, account: str, value: str) -> None:
        raise CredentialsError(f"security could not save {value}")

    asked = start(keychain_set=fail)
    status, _, text = asked.post({"SHOP_PW": TYPED, SAVE_FIELD: "1"})
    assert status == 200
    assert "Not saved to your Keychain: SHOP_PW." in text
    assert TYPED not in text
    answer = asked.result()
    assert answer is not None
    assert (answer.values, answer.saved, answer.not_saved) == ({"SHOP_PW": TYPED}, [], ["SHOP_PW"])
    out, err = capfd.readouterr()
    assert TYPED not in out + err + caplog.text


def test_a_browser_that_cannot_open_stops_the_page() -> None:
    urls: list[str] = []

    def opener(url: str) -> bool:
        urls.append(url)
        return False

    with pytest.raises(CredentialsError) as caught:
        ask(resolved(), timeout=5, opener=opener)
    assert "token" not in str(caught.value)
    assert urls[0].rsplit("/", 1)[1] not in str(caught.value)
    with pytest.raises(ConnectionRefusedError):
        http.client.HTTPConnection("127.0.0.1", urlsplit(urls[0]).port, timeout=2).connect()


@pytest.mark.live
def test_a_real_browser_submits_the_form(tmp_path: Path) -> None:
    from playwright.sync_api import sync_playwright

    urls: queue.Queue[str] = queue.Queue()
    outcome: list[Submitted | None] = []

    def opener(url: str) -> bool:
        urls.put(url)
        return True

    thread = threading.Thread(
        target=lambda: outcome.append(ask(resolved(), timeout=30, opener=opener)),
        daemon=True,
    )
    thread.start()
    url = urls.get(timeout=5)
    binary = chrome.executable()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=binary, headless=True)
        tab = browser.new_page()
        tab.goto(url)
        tab.fill('input[name="SHOP_PW"]', TYPED)
        tab.click("button[type=submit]")
        tab.wait_for_selector("text=Saved for this run.")
        assert TYPED not in tab.content()
        browser.close()
    thread.join(5)
    assert outcome[0] is not None
    assert outcome[0].values == {"SHOP_PW": TYPED}
