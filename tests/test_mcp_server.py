import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any, cast

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import TextContent

from voiceqa import __version__, mcp_server
from voiceqa.driver import Driver
from voiceqa.mcp_server import build

BROWSER_TOOLS = {
    "browser_open",
    "browser_snapshot",
    "browser_click",
    "browser_type",
    "browser_select",
    "browser_press",
    "browser_wait",
    "browser_screenshot",
    "browser_resume",
    "run_plan",
    "run_step",
    "run_summary",
}
RUN_TOOLS = {
    "run_start",
    "run_end",
    "check_consistency",
    "check_api",
    "check_rules",
    "check_ui",
    "check_known",
    "db_query",
    "run_e2e",
    "report_bug",
    "credentials_request",
    "doctor",
}


async def call(server: Any, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    # FastMCP annotates call_tool loosely; at runtime it returns (content, structured).
    _, structured = cast(tuple[Any, dict[str, Any]], await server.call_tool(tool, args))
    return structured


async def test_ping_tool() -> None:
    assert await call(build(), "ping", {}) == {"ok": True, "version": __version__}


NARROW: dict[str, Any] = {"dry_run": False, "writes": None}


class FakeDriver:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def __getattr__(self, method: str) -> Any:
        async def act(*args: Any, **kwargs: Any) -> dict[str, Any]:
            self.calls.append((method, args, kwargs))
            return {"ok": True, "action": method}

        return act

    def summary(self) -> dict[str, Any]:
        return {"steps": [{"name": "open", "start": 1.0, "end": 2.0}]}


async def test_browser_tools_share_one_driver_made_on_first_use() -> None:
    fake = FakeDriver()
    made: list[FakeDriver] = []

    def make() -> Driver:
        made.append(fake)
        return cast(Driver, fake)

    server = build(make)
    assert {tool.name for tool in await server.list_tools()} >= BROWSER_TOOLS
    await call(server, "ping", {})
    assert made == []

    assert await call(server, "browser_open", {"url": "http://127.0.0.1:8000/"}) == {
        "ok": True,
        "action": "open",
    }
    await call(server, "browser_snapshot", {})
    await call(server, "browser_click", {"ref": "e2"})
    await call(server, "browser_click", {"role": "button", "name": "Save", "dry_run": True})
    await call(server, "browser_type", {"ref": "e3", "text": "pen", "submit": True})
    await call(server, "browser_select", {"ref": "e4", "option": "Large", "writes": "observe"})
    await call(server, "browser_press", {"key": "Enter"})
    await call(server, "browser_wait", {"text": "Saved", "timeout": 2})
    await call(server, "browser_screenshot", {})
    await call(server, "run_plan", {"steps": ["Open the shop", "Buy a pen"]})
    await call(server, "run_step", {"step": 2})
    await call(server, "browser_resume", {})
    summary = await call(server, "run_summary", {})

    assert made == [fake]
    assert summary["steps"][0]["name"] == "open"
    assert fake.calls == [
        ("open", ("http://127.0.0.1:8000/",), {}),
        ("snapshot", (), {}),
        ("click", ("e2",), {"role": None, "name": None, **NARROW}),
        ("click", (None,), {"role": "button", "name": "Save", **NARROW, "dry_run": True}),
        ("type", ("e3", "pen"), {"submit": True, **NARROW}),
        ("select", ("e4", "Large"), {**NARROW, "writes": "observe"}),
        ("press", ("Enter",), NARROW),
        ("wait_for", ("Saved",), {"network_idle": False, "timeout": 2.0}),
        ("screenshot", (), {}),
        ("run_plan", (["Open the shop", "Buy a pen"],), {}),
        ("run_step", (2,), {}),
        ("resume", (), {}),
    ]


async def test_snapshot_text_is_marked_untrusted() -> None:
    class Reader(FakeDriver):
        async def snapshot(self) -> dict[str, Any]:
            return {"ok": True, "untrusted_page_text": "- button [ref=e1]"}

    fake = Reader()
    result = await call(build(lambda: cast(Driver, fake)), "browser_snapshot", {})
    assert result == {"ok": True, "untrusted_page_text": "- button [ref=e1]"}


async def test_writes_accepts_only_the_profile_values() -> None:
    server = build(lambda: cast(Driver, FakeDriver()))
    with pytest.raises(Exception, match="writes"):
        await call(server, "browser_click", {"ref": "e1", "writes": "everything"})


def test_the_default_driver_needs_playwright(monkeypatch: pytest.MonkeyPatch) -> None:
    assert isinstance(mcp_server._default_driver(), Driver)
    monkeypatch.setitem(sys.modules, "voiceqa.driver", None)
    with pytest.raises(RuntimeError, match=re.escape("voiceqa[browser]")):
        mcp_server._default_driver()


def _voiceqa_command() -> str:
    # Prefer the entry point next to the running interpreter so the test uses this venv.
    script = Path(sys.executable).parent / "voiceqa"
    found = str(script) if script.exists() else shutil.which("voiceqa")
    assert found, "voiceqa entry point not installed"
    return found


async def test_stdio_server_answers_initialize_and_ping() -> None:
    params = StdioServerParameters(command=_voiceqa_command(), args=["mcp"], env=dict(os.environ))
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        init = await session.initialize()
        assert init.serverInfo.name == "voiceqa"

        tools = await session.list_tools()
        assert {tool.name for tool in tools.tools} == {"ping", *BROWSER_TOOLS, *RUN_TOOLS}

        result = await session.call_tool("ping", {})
        assert not result.isError
        first = result.content[0]
        assert isinstance(first, TextContent)
        assert json.loads(first.text) == {"ok": True, "version": __version__}
