import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any, cast

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import TextContent

from voiceqa import __version__
from voiceqa.mcp_server import build


async def test_ping_tool() -> None:
    result = await build().call_tool("ping", {})
    # FastMCP annotates call_tool loosely; at runtime it returns (content, structured).
    _, structured = cast(tuple[Any, dict[str, Any]], result)
    assert structured == {"ok": True, "version": __version__}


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
        assert "ping" in {tool.name for tool in tools.tools}

        result = await session.call_tool("ping", {})
        assert not result.isError
        first = result.content[0]
        assert isinstance(first, TextContent)
        assert json.loads(first.text) == {"ok": True, "version": __version__}
