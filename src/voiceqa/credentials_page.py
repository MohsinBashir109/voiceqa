"""A one-time page on 127.0.0.1 where the user types the credentials a run is missing.

It opens in the user's default browser, never the test browser Claude drives. Values stay in
memory: they are never logged, echoed back in a page or put in an exception.
"""

import hmac
import html
import secrets
import sys
import threading
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qsl

from voiceqa import credentials
from voiceqa.credentials import Resolved

TIMEOUT = 300.0
MAX_BODY = 64 * 1024
# Not a valid environment variable name, so it can never collide with a credential.
SAVE_FIELD = "save-to-keychain"
FORM_TYPE = "application/x-www-form-urlencoded"
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"
    ),
    # Not no-referrer: under it browsers send `Origin: null` on the form's POST, failing the check.
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
}

Opener = Callable[[str], object]
KeychainSet = Callable[[str, str, str], None]

STYLE = """
body { font: 15px/1.5 -apple-system, system-ui, sans-serif; max-width: 34rem; margin: 3rem auto;
  padding: 0 1rem; color: #1d1d1f; background: #fff; }
@media (prefers-color-scheme: dark) { body { color: #f5f5f7; background: #1d1d1f; } }
h1 { font-size: 1.3rem; margin-bottom: .25rem; }
p.lead { margin-top: 0; opacity: .75; }
ul { padding-left: 1.2rem; }
code { font-size: .9em; }
label { display: block; margin: 1rem 0 .25rem; font-weight: 600; }
input[type=password] { width: 100%; box-sizing: border-box; padding: .5rem; font: inherit; }
.save { display: flex; gap: .5rem; align-items: baseline; margin-top: 1.25rem; font-weight: 400; }
.hint { margin: .25rem 0 0 1.6rem; font-size: .9em; opacity: .75; }
.error { padding: .5rem .75rem; border: 1px solid #c62828; border-radius: 6px; }
button { margin-top: 1.5rem; padding: .55rem 1.2rem; font: inherit; cursor: pointer; }
"""


@dataclass(frozen=True)
class Submitted:
    values: dict[str, str] = field(repr=False)
    saved: list[str]
    not_saved: list[str]


def open_default(url: str) -> bool:
    """The user's default browser; osascript reads the URL on stdin, so `ps` never shows it."""
    if sys.platform == "darwin":
        return webbrowser.get("macosx").open(url)
    return webbrowser.open(url)


def _page(title: str, body: str) -> bytes:
    return (
        f'<!doctype html><html lang="en"><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{title}</title><style>{STYLE}</style><body>{body}</body></html>"
    ).encode()


class Page(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, resolved: Resolved, keychain_set: KeychainSet) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.resolved = resolved
        self.keychain_set = keychain_set
        self.port = self.server_address[1]
        self.token = secrets.token_urlsafe(32)
        self.path = f"/{self.token}"
        self.url = f"http://127.0.0.1:{self.port}{self.path}"
        self.origin = f"http://127.0.0.1:{self.port}"
        self.answer: Submitted | None = None
        self.done = threading.Event()
        self.lock = threading.Lock()

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass  # a traceback on stderr could carry form data

    def form(self, error: str = "") -> bytes:
        project = html.escape(self.resolved.project)
        found = [
            f"<li><code>{html.escape(name)}</code>: {html.escape(source)}</li>"
            for name, source in self.resolved.sources.items()
            if name not in self.resolved.missing
        ]
        inputs = [
            f'<label for="f{i}">{html.escape(name)}</label>'
            f'<input id="f{i}" name="{html.escape(name)}" type="password" '
            'autocomplete="off" required>'
            for i, name in enumerate(self.resolved.missing)
        ]
        service = html.escape(credentials.service(self.resolved.project))
        body = [
            f"<h1>Credentials for {project}</h1>",
            '<p class="lead">voiceqa needs these for this run. Claude never sees them.</p>',
            f'<p class="error" role="alert">{html.escape(error)}</p>' if error else "",
            "<h2>Found</h2><ul>" + "".join(found) + "</ul>" if found else "",
            f'<form method="post" action="{self.path}">',
            *inputs,
            f'<label class="save"><input type="checkbox" name="{SAVE_FIELD}" value="1">'
            "Save to my macOS Keychain</label>",
            f'<p class="hint">Stored under service <code>{service}</code>, one entry per name.</p>',
            '<button type="submit">Use for this run</button></form>',
        ]
        return _page(f"voiceqa: credentials for {project}", "".join(body))

    def accept(self, fields: list[tuple[str, str]]) -> Submitted | str:
        """The submitted values, or why the form is shown again (never naming a value)."""
        names = [name for name, _ in fields]
        if len(set(names)) != len(names):
            return "Each name may be sent once."
        save = SAVE_FIELD in names
        values = {name: value for name, value in fields if name != SAVE_FIELD}
        if set(values) - set(self.resolved.missing):
            return "The form held a field this page did not ask for."
        if any(not values.get(name) for name in self.resolved.missing):
            return "Fill in every name."
        saved: list[str] = []
        not_saved: list[str] = []
        if save:
            svc = credentials.service(self.resolved.project)
            for name, value in values.items():
                try:
                    self.keychain_set(svc, name, value)
                except Exception:
                    not_saved.append(name)
                else:
                    saved.append(name)
        return Submitted(values, saved, not_saved)


class _Handler(BaseHTTPRequestHandler):
    server: Page
    timeout = 30
    server_version = "voiceqa"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self._send(code, b"")

    def _send(self, status: int, body: bytes) -> None:
        self.send_response(status)
        for name, value in HEADERS.items():
            self.send_header(name, value)
        if body:
            self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if body:
            self.wfile.write(body)
        self.close_connection = True

    def _allowed(self) -> bool:
        page = self.server
        sent = self.path.encode("latin-1", "replace")
        if page.answer is not None or not hmac.compare_digest(sent, page.path.encode()):
            self._send(404, b"")
            return False
        if self.headers.get("Host") != f"127.0.0.1:{page.port}":
            self._send(403, b"")
            return False
        return True

    def do_GET(self) -> None:
        if self._allowed():
            self._send(200, self.server.form())

    def do_POST(self) -> None:
        if not self._allowed():
            return
        page = self.server
        origin = self.headers.get("Origin")
        if origin is not None and origin != page.origin:
            self._send(403, b"")
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._send(411, b"")
            return
        if not 0 <= length <= MAX_BODY:
            self._send(413, b"")
            return
        raw = self.rfile.read(length)
        kind = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        try:
            text = raw.decode("utf-8")
            fields = parse_qsl(text, keep_blank_values=True, strict_parsing=True)
        except (UnicodeDecodeError, ValueError):
            fields = None
        if kind != FORM_TYPE or fields is None:
            self._send(400, page.form("The form could not be read. Try again."))
            return
        with page.lock:
            if page.answer is not None:
                self._send(404, b"")
                return
            outcome = page.accept(fields)
            if isinstance(outcome, str):
                self._send(400, page.form(outcome))
                return
            page.answer = outcome
        self._send(200, _done(outcome))
        page.done.set()


def _done(answer: Submitted) -> bytes:
    lines = ["<h1>Saved for this run.</h1><p>You can close this tab.</p>"]
    if answer.saved:
        names = ", ".join(html.escape(n) for n in answer.saved)
        lines.append(f"<p>Saved to your Keychain: {names}.</p>")
    if answer.not_saved:
        names = ", ".join(html.escape(n) for n in answer.not_saved)
        lines.append(f"<p>Not saved to your Keychain: {names}. They still count for this run.</p>")
    return _page("voiceqa: saved", "".join(lines))


def ask(
    resolved: Resolved,
    *,
    timeout: float = TIMEOUT,
    opener: Opener = open_default,
    keychain_set: KeychainSet = credentials.keychain_set,
) -> Submitted | None:
    """Show the page until one valid submit or `timeout` seconds; None when nothing came."""
    page = Page(resolved, keychain_set)
    thread = threading.Thread(target=page.serve_forever, daemon=True)
    thread.start()
    try:
        if opener(page.url) is False:
            raise credentials.CredentialsError("the default browser could not be opened")
        page.done.wait(timeout)
    finally:
        page.shutdown()
        page.server_close()
        thread.join()
    return page.answer
