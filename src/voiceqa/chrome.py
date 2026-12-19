"""Launch the shared test browser and find it again.

voiceqa runs Playwright's Chrome for Testing, not the user's Google Chrome: it is a separate
macOS app (`com.google.chrome.for.testing`), so Freefall can target it by name and the user's
own Chrome is never driven or recorded. See docs/spike-chrome.md.
"""

import ipaddress
import json
import subprocess
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

PROFILE_DIR = Path.home() / ".voiceqa" / "browser-profile"
APP_NAME = "Google Chrome for Testing"
BUNDLE_ID = "com.google.chrome.for.testing"

_FLAGS = (
    "--remote-debugging-port=0",
    "--no-first-run",
    "--no-default-browser-check",
    # The binary is ad-hoc signed, so the real keychain would prompt after every browser update.
    "--use-mock-keychain",
    # Freefall reads pages through macOS Accessibility; Chromium builds that tree only on request.
    "--force-renderer-accessibility",
)


class ChromeError(RuntimeError):
    pass


@dataclass(frozen=True)
class Endpoint:
    """A running browser's DevTools endpoint, always on loopback."""

    http_url: str
    ws_url: str
    browser: str
    pid: int | None = None


def require_loopback(url: str) -> str:
    host = urlsplit(url).hostname or ""
    if host != "localhost":
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ChromeError(f"refusing a DevTools endpoint off this machine: {url}")
    return url


def executable() -> Path:
    """Playwright's Chrome for Testing for the installed Playwright version."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise ChromeError("Playwright is missing: pip install 'voiceqa[browser]'") from e
    with sync_playwright() as p:
        path = Path(p.chromium.executable_path)
    if not path.exists():
        raise ChromeError("Chrome for Testing is not installed: playwright install chromium")
    return path


def probe(http_url: str, timeout: float = 1.0) -> Endpoint | None:
    """The endpoint answering at `http_url`, or None when nothing does."""
    require_loopback(http_url)
    try:
        with urllib.request.urlopen(f"{http_url}/json/version", timeout=timeout) as resp:
            info = json.load(resp)
        ws_url, browser = info["webSocketDebuggerUrl"], info["Browser"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return Endpoint(http_url, require_loopback(ws_url), browser)


def find_running(profile: Path = PROFILE_DIR) -> Endpoint | None:
    """The browser using `profile`, found through the port file Chrome writes into it."""
    try:
        port, ws_path = (profile / "DevToolsActivePort").read_text().split()[:2]
    except (OSError, ValueError):
        return None
    endpoint = probe(f"http://127.0.0.1:{port}")
    # A stale port file can point at a port some other browser has taken since.
    if endpoint is None or not endpoint.ws_url.endswith(ws_path):
        return None
    return endpoint


def launch(
    profile: Path = PROFILE_DIR,
    *,
    url: str = "about:blank",
    headless: bool = False,
    browser: Path | None = None,
    timeout: float = 20.0,
) -> Endpoint:
    """Start the browser on `profile` with a loopback debugging port; it outlives this process."""
    if find_running(profile) is not None:
        raise ChromeError(f"a browser is already running on {profile}")
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    args = [str(browser or executable()), f"--user-data-dir={profile}", *_FLAGS]
    if headless:
        args.append("--headless=new")
    proc = subprocess.Popen(
        [*args, url],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise ChromeError(f"the browser exited with code {proc.returncode} on start")
        endpoint = find_running(profile)
        if endpoint is not None:
            return Endpoint(endpoint.http_url, endpoint.ws_url, endpoint.browser, proc.pid)
        time.sleep(0.1)
    proc.kill()
    proc.wait()
    raise ChromeError(f"the browser opened no debugging port within {timeout:g}s")


def ensure_running(
    profile: Path = PROFILE_DIR, *, url: str = "about:blank", headless: bool = False
) -> Endpoint:
    """The browser already running on `profile`, or a new one opened at `url`."""
    return find_running(profile) or launch(profile, url=url, headless=headless)
