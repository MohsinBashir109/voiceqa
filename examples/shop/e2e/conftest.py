import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Browser, Page, sync_playwright

APP = Path(__file__).resolve().parent.parent / "app.py"


@dataclass
class Shop:
    url: str
    db_path: Path

    def api(self, path: str, method: str = "GET", body: object = None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.url + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req) as res:
                return json.load(res)
        except urllib.error.HTTPError as err:
            return json.load(err)

    def query(self, sql: str, *args: object) -> list[tuple[Any, ...]]:
        db = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        try:
            return db.execute(sql, args).fetchall()
        finally:
            db.close()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="session")
def shop(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Shop]:
    db_path = tmp_path_factory.mktemp("shop") / "shop.db"
    port = free_port()
    # VOICEQA_SHOP_BUG passes through from the environment, so a planted bug reaches the app.
    proc = subprocess.Popen(
        [sys.executable, str(APP), "--port", str(port), "--db", str(db_path)],
        env=os.environ.copy(),
    )
    shop = Shop(f"http://127.0.0.1:{port}", db_path)
    deadline = time.monotonic() + 10
    while True:
        try:
            if shop.api("/api/health")["success"]:
                break
        except OSError:
            if proc.poll() is not None or time.monotonic() > deadline:
                proc.kill()
                raise RuntimeError("shop did not start") from None
            time.sleep(0.1)
    yield shop
    proc.terminate()
    proc.wait(timeout=5)


@pytest.fixture(scope="session")
def shop_browser() -> Iterator[Browser]:
    with sync_playwright() as pw:
        chromium = pw.chromium.launch(headless=True)
        yield chromium
        chromium.close()


@pytest.fixture
def ui(shop_browser: Browser, shop: Shop) -> Iterator[Page]:
    context = shop_browser.new_context(base_url=shop.url)
    page = context.new_page()
    yield page
    context.close()
