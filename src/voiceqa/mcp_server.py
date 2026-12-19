from typing import Any

from mcp.server.fastmcp import FastMCP

from voiceqa import __version__


def build() -> FastMCP:
    server = FastMCP("voiceqa")

    @server.tool()
    def ping() -> dict[str, Any]:
        """Report that the voiceqa server is up, with its version."""
        return {"ok": True, "version": __version__}

    return server


def run() -> None:
    build().run(transport="stdio")
