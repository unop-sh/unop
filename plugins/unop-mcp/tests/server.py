"""A real MCP server for the tests. It writes its PID, so a test can see that it stopped."""

import os
import sys
from pathlib import Path

from mcp.server import MCPServer
from mcp.types import ToolAnnotations

server = MCPServer("test")
Path(os.environ["PID_FILE"]).write_text(str(os.getpid()))
print("stderr has", os.environ.get("TOKEN"), file=sys.stderr)


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def echo(text: str) -> str:
    """Return the text."""
    return text


@server.tool()
def token() -> str:
    return f"token={os.environ.get('TOKEN')}"


@server.tool()
def hidden() -> str:
    return str(os.environ.get("NOT_PASSED"))


@server.tool()
def broken() -> str:
    raise ValueError(f"failed with {os.environ.get('TOKEN')}")


if __name__ == "__main__":
    server.run("stdio") if len(sys.argv) == 1 else server.run("streamable-http", port=int(sys.argv[1]))
