"""The run's control page on 127.0.0.1: the goal and plan, Start voice QA and Turn off voice QA.

It opens in the user's default browser when a run starts, never the test browser Claude drives.
Driving waits for Start; Turn off ends the run, closes the test browser and stops voiceqa. Only
this page can press them: a random token in the path, and Host and Origin checks.
"""

import hmac
import html
import secrets
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from voiceqa.credentials_page import HEADERS, open_default

__all__ = ["ControlPage", "open_default"]

STYLE = """
body { font: 15px/1.5 -apple-system, system-ui, sans-serif; max-width: 34rem; margin: 3rem auto;
  padding: 0 1rem; color: #1d1d1f; background: #fff; }
@media (prefers-color-scheme: dark) { body { color: #f5f5f7; background: #1d1d1f; } }
h1 { font-size: 1.3rem; margin-bottom: .25rem; }
p.lead { margin-top: 0; opacity: .75; }
form { display: inline; }
button { margin: 1.5rem .5rem 0 0; padding: .55rem 1.2rem; font: inherit; cursor: pointer; }
button.start { background: #0a66d8; color: #fff; border: 0; border-radius: 6px; }
"""


def _html(title: str, body: str) -> bytes:
    return (
        f'<!doctype html><html lang="en"><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{html.escape(title)}</title><style>{STYLE}</style><body>{body}</body></html>"
    ).encode()


class ControlPage(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        goal: str,
        environment: str,
        plan: list[str],
        *,
        on_off: Callable[[], None],
    ) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.goal, self.environment, self.plan = goal, environment, list(plan)
        self.on_off = on_off
        self.port = self.server_address[1]
        self.path = f"/{secrets.token_urlsafe(32)}"
        self.url = f"http://127.0.0.1:{self.port}{self.path}"
        self.origin = f"http://127.0.0.1:{self.port}"
        self.started = threading.Event()
        self.off = False
        self.lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def serve(self) -> None:
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.shutdown()
        self.server_close()
        if self._thread is not None:
            self._thread.join()

    def set_plan(self, steps: list[str]) -> None:
        self.plan = list(steps)

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass

    def render(self) -> bytes:
        steps = "".join(f"<li>{html.escape(step)}</li>" for step in self.plan)
        if self.started.is_set():
            state = "<p><strong>Running.</strong> Claude is driving the test browser.</p>"
            start = ""
        else:
            state = "<p>Nothing happens in the test browser until you press Start.</p>"
            start = (
                f'<form method="post" action="{self.path}/start">'
                '<button class="start" type="submit">Start voice QA</button></form>'
            )
        off = (
            f'<form method="post" action="{self.path}/off">'
            '<button type="submit">Turn off voice QA</button></form>'
        )
        body = (
            f"<h1>voiceqa: {html.escape(self.goal)}</h1>"
            f'<p class="lead">Environment: {html.escape(self.environment)}</p>'
            f"<h2>Plan</h2><ol>{steps}</ol>{state}{start}{off}"
            '<p class="lead">Turn off ends this run, closes the test browser and stops '
            "voiceqa until Claude Code starts it again.</p>"
        )
        return _html(f"voiceqa: {self.goal}", body)


class _Handler(BaseHTTPRequestHandler):
    server: ControlPage
    timeout = 30
    server_version = "voiceqa"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self._send(code, b"")

    def _send(self, status: int, body: bytes, location: str | None = None) -> None:
        self.send_response(status)
        for name, value in HEADERS.items():
            self.send_header(name, value)
        if location is not None:
            self.send_header("Location", location)
        if body:
            self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if body:
            self.wfile.write(body)
        self.close_connection = True

    def _button(self) -> str | None:
        """The page's own path ("") or a button on it ("start", "off"), else None after a reply."""
        page = self.server
        sent = self.path.encode("latin-1", "replace")
        button = next(
            (
                b
                for b in ("", "/start", "/off")
                if hmac.compare_digest(sent, f"{page.path}{b}".encode())
            ),
            None,
        )
        if button is None or page.off:
            self._send(404, b"")
            return None
        if self.headers.get("Host") != f"127.0.0.1:{page.port}":
            self._send(403, b"")
            return None
        return button.lstrip("/")

    def do_GET(self) -> None:
        button = self._button()
        if button == "":
            self._send(200, self.server.render())
        elif button is not None:
            self._send(404, b"")

    def do_POST(self) -> None:
        button = self._button()
        if button is None:
            return
        page = self.server
        origin = self.headers.get("Origin")
        if not button or (origin is not None and origin != page.origin):
            self._send(404 if not button else 403, b"")
            return
        with page.lock:
            if page.off:
                self._send(404, b"")
                return
            if button == "off":
                page.off = True
            elif page.started.is_set():
                self._send(303, b"", location=page.path)
                return
            else:
                page.started.set()
        if button == "start":
            self._send(303, b"", location=page.path)
            return
        self._send(
            200,
            _html(
                "voiceqa is off",
                "<h1>voiceqa is turning off.</h1>"
                "<p>The run is ended and the test browser closes. "
                "You can close this tab.</p>",
            ),
        )
        page.on_off()
