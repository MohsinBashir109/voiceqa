import http.client
from collections.abc import Iterator

import pytest

from voiceqa.control_page import ControlPage


@pytest.fixture
def page() -> Iterator[ControlPage]:
    calls: list[str] = []
    made = ControlPage(
        "Check <the> books",
        "local",
        ["Open the shop", "Filter by books"],
        on_off=lambda: calls.append("off"),
    )
    made.calls = calls  # type: ignore[attr-defined]
    made.serve()
    yield made
    made.close()


def send(
    page: ControlPage, method: str, path: str, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str], str]:
    conn = http.client.HTTPConnection("127.0.0.1", page.port, timeout=5)
    sent = {"Content-Type": "application/x-www-form-urlencoded"} if method == "POST" else {}
    conn.request(
        method, path, body=b"" if method == "POST" else None, headers=sent | (headers or {})
    )
    response = conn.getresponse()
    text = response.read().decode()
    conn.close()
    return response.status, dict(response.getheaders()), text


def press(page: ControlPage, button: str, **headers: str) -> tuple[int, dict[str, str], str]:
    return send(page, "POST", f"{page.path}/{button}", {"Origin": page.origin} | headers)


def test_the_page_shows_the_run_and_waits_for_start(page: ControlPage) -> None:
    status, headers, text = send(page, "GET", page.path)
    assert status == 200
    assert "default-src 'none'" in headers["Content-Security-Policy"]
    assert "Check &lt;the&gt; books" in text
    assert "<li>Open the shop</li><li>Filter by books</li>" in text
    assert "Start voice QA" in text
    assert "Turn off voice QA" in text
    assert not page.started.is_set()

    page.set_plan(["Only <this>"])
    assert "<li>Only &lt;this&gt;</li>" in send(page, "GET", page.path)[2]


def test_start_lets_the_run_drive_once(page: ControlPage) -> None:
    status, headers, _ = press(page, "start")
    assert (status, headers["Location"]) == (303, page.path)
    assert page.started.is_set()
    text = send(page, "GET", page.path)[2]
    assert "Start voice QA" not in text
    assert "Running" in text
    assert press(page, "start")[0] == 303  # a second press changes nothing
    assert page.calls == []  # type: ignore[attr-defined]


def test_turn_off_is_called_once_and_the_page_says_so(page: ControlPage) -> None:
    status, _, text = press(page, "off")
    assert status == 200
    assert "turning off" in text
    assert page.calls == ["off"]  # type: ignore[attr-defined]
    assert press(page, "off")[0] == 404
    assert press(page, "start")[0] == 404
    assert not page.started.is_set()


@pytest.mark.parametrize(
    ("method", "path", "headers", "status"),
    [
        ("GET", "/nope", {}, 404),
        ("POST", "/nope/start", {}, 404),
        ("GET", "{path}/start", {}, 404),
        ("POST", "{path}", {}, 404),
        ("GET", "{path}", {"Host": "evil.example"}, 403),
        ("POST", "{path}/start", {"Origin": "http://evil.example"}, 403),
        ("POST", "{path}/off", {"Origin": "null"}, 403),
    ],
)
def test_only_this_page_on_this_host_can_press_its_buttons(
    page: ControlPage, method: str, path: str, headers: dict[str, str], status: int
) -> None:
    assert send(page, method, path.format(path=page.path), headers)[0] == status
    assert page.calls == []  # type: ignore[attr-defined]
    assert not page.started.is_set()


def test_closing_stops_serving() -> None:
    made = ControlPage("goal", "local", [], on_off=lambda: None)
    made.serve()
    port = made.port
    made.close()
    with pytest.raises(ConnectionRefusedError):
        http.client.HTTPConnection("127.0.0.1", port, timeout=2).connect()
