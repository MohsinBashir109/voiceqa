import json
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from voiceqa import chrome
from voiceqa.chrome import ChromeError, Endpoint

WS_PATH = "/devtools/browser/0b1e"


@pytest.fixture
def devtools() -> Iterator[int]:
    """A loopback stand-in for Chrome's /json/version."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            port = self.headers["Host"].rsplit(":", 1)[1]
            body = json.dumps(
                {"Browser": "Chrome/161", "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}{WS_PATH}"}
            ).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:9222",
        "ws://127.0.0.1:1/devtools/browser/x",
        "http://localhost:9222",
        "http://[::1]:9222",
    ],
)
def test_loopback_accepted(url: str) -> None:
    assert chrome.require_loopback(url) == url


@pytest.mark.parametrize(
    "url", ["http://10.0.0.5:9222", "http://0.0.0.0:9222", "ws://example.com/devtools", "9222"]
)
def test_non_loopback_refused(url: str) -> None:
    with pytest.raises(ChromeError, match="off this machine"):
        chrome.require_loopback(url)


def test_probe(devtools: int) -> None:
    endpoint = chrome.probe(f"http://127.0.0.1:{devtools}")
    assert endpoint == Endpoint(
        f"http://127.0.0.1:{devtools}", f"ws://127.0.0.1:{devtools}{WS_PATH}", "Chrome/161"
    )


def test_probe_nothing_listening(devtools: int) -> None:
    assert chrome.probe("http://127.0.0.1:9", timeout=0.2) is None


def test_find_running(tmp_path: Path, devtools: int) -> None:
    assert chrome.find_running(tmp_path) is None
    port_file = tmp_path / "DevToolsActivePort"
    port_file.write_text(f"{devtools}\n{WS_PATH}\n")
    found = chrome.find_running(tmp_path)
    assert found is not None
    assert found.ws_url.endswith(WS_PATH)
    # A stale file whose port now belongs to another browser.
    port_file.write_text(f"{devtools}\n/devtools/browser/other\n")
    assert chrome.find_running(tmp_path) is None
    port_file.write_text("garbage")
    assert chrome.find_running(tmp_path) is None


def test_launch_refuses_a_second_browser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chrome, "find_running", lambda _: Endpoint("h", "w", "b"))
    with pytest.raises(ChromeError, match="already running"):
        chrome.launch(tmp_path, browser=Path(sys.executable))


def test_launch_reports_an_early_exit(tmp_path: Path) -> None:
    with pytest.raises(ChromeError, match="exited with code"):
        chrome.launch(tmp_path / "profile", browser=Path("/usr/bin/false"))
    assert (tmp_path / "profile").stat().st_mode & 0o777 == 0o700


def test_launch_times_out(tmp_path: Path) -> None:
    sleeper = tmp_path / "sleeper"
    sleeper.write_text("#!/bin/sh\nexec sleep 30\n")
    sleeper.chmod(0o755)
    with pytest.raises(ChromeError, match="no debugging port"):
        chrome.launch(tmp_path / "profile", browser=sleeper, timeout=0.3)


def test_ensure_running_reuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    running = Endpoint("http://127.0.0.1:1", "ws://127.0.0.1:1/x", "Chrome")
    monkeypatch.setattr(chrome, "find_running", lambda _: running)
    monkeypatch.setattr(chrome, "launch", lambda *a, **k: pytest.fail("launched a second browser"))
    assert chrome.ensure_running(tmp_path) is running
