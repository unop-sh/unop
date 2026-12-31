"""MCP servers as a ToolProvider. The tool <server>__<tool> of this provider is mcp__<server>__<tool> in unop."""

import asyncio
import contextlib
import json
import os
import re
import sys
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx2
from mcp import Client, MCPError, StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from unop.contracts import BlockedRequest, Json, ToolSpec
from unop.defaults.secrets import Redactor

KEYS = {"command", "args", "env", "url", "headers", "type"}
VARIABLE = re.compile(r"\$\{(\w+)(?::-([^}]*))?\}")
NOT_EXECUTED = {-32700, -32600, -32601, -32602, -32020, -32022}  # the server rejected the message, not the work
MAX_PAGES = 100


class McpError(Exception):
    """A server is not usable, or a tool returned an error."""


def first(error: Exception) -> Exception:
    """The SDK puts the cause in nested groups."""
    while isinstance(error, ExceptionGroup):
        error = error.exceptions[0]
    return error


class McpTools:
    def __init__(self, *, servers: Mapping[str, Mapping[str, Any]] | None = None, config: str | None = None,
                 read_only: Sequence[str] = (), timeout_s: float = 60, allow_insecure_http: bool = False,
                 sink: Mapping[str, Any] | None = None) -> None:
        self._sink = dict(sink or {})  # for events:mcp, which has the same table
        self._insecure = allow_insecure_http  # headers can go over http: only for a network that you trust
        self._tables = dict(servers or {})
        self._config = config
        self._read_only = set(read_only)
        self._timeout_s = timeout_s
        self._servers: dict[str, _Server] | None = None

    def _load(self) -> dict[str, "_Server"]:
        """[plugins.mcp.servers] wins over the file for the same name."""
        if self._servers is None:
            tables: dict[str, Any] = {}
            if self._config:
                try:
                    tables = dict(json.loads(Path(self._config).read_text(encoding="utf-8"))["mcpServers"])
                except (OSError, ValueError, KeyError, TypeError) as error:
                    raise McpError(f"{self._config}: no readable mcpServers object ({type(error).__name__})") from None
            tables |= self._tables
            self._servers = {name: _Server(name, table, self._timeout_s, self._insecure) for name, table in tables.items()}
        return self._servers

    async def tools(self) -> Sequence[ToolSpec]:
        servers = self._load().values()
        found = await asyncio.gather(*(server.tools() for server in servers), return_exceptions=True)
        specs: list[ToolSpec] = []
        for server, result in zip(servers, found):
            if isinstance(result, McpError):  # the tools of the other servers stay available
                print(f"warning: {result}", file=sys.stderr)
            elif isinstance(result, BaseException):
                raise result
            else:
                specs += [self._spec(f"{server.name}__{name}", schema) for name, schema in result.items()]
        return specs

    def _spec(self, name: str, schema: Mapping[str, Json]) -> ToolSpec:
        # The readOnlyHint of a server is a claim of the server. Only the operator can say that a tool only reads.
        read = name in self._read_only
        return ToolSpec(name, schema, "read" if read else "mutate", None, not read)

    async def call(self, name: str, args: Mapping[str, Json], external_key: str) -> Json:
        server_name, _, tool = name.partition("__")
        server = self._load().get(server_name)
        if server is None:
            raise BlockedRequest(f"no MCP server {server_name}")
        try:
            if tool not in await server.tools():
                raise BlockedRequest(f"MCP server {server_name} has no tool {tool}")
        except McpError as error:  # no session, thus no effect
            raise BlockedRequest(str(error)) from None
        return await server.call(tool, args)


class _Server:
    """One connection. One task opens and closes it, because the SDK needs the same task for both.

    The end of the event loop cancels this task. The SDK then closes stdin and stops the process.
    """

    def __init__(self, name: str, table: Mapping[str, Any], timeout_s: float, insecure: bool = False, settings: str = "mcp") -> None:
        if not re.fullmatch(r"[A-Za-z0-9-]+(_[A-Za-z0-9-]+)*", name):
            raise McpError(f"MCP server name {name!r}: use letters, digits, '-', and single '_'")
        if unknown := set(table) - KEYS:
            raise McpError(f"MCP server {name}: unknown key {min(unknown)}")
        if ("command" in table) == ("url" in table):
            raise McpError(f"MCP server {name}: set command or url")
        if VARIABLE.search(json.dumps([table.get("command"), table.get("args"), table.get("url")])):
            raise McpError(f"MCP server {name}: ${{NAME}} is permitted only in env and headers. Other users can see arguments")
        if table.get("type") == "sse":
            raise McpError(f"MCP server {name}: the sse transport is obsolete. Use streamable HTTP")
        self.name, self._table, self._timeout_s, self._insecure = name, table, timeout_s, insecure
        self._settings = settings  # the name of the table in policy.toml
        self._secrets: list[str] = []
        self._ready: asyncio.Future[Client] | None = None
        self._task: asyncio.Task[None] | None = None
        self._tools: dict[str, dict[str, Json]] | None = None
        self._listing = asyncio.Lock()

    def _value(self, text: str) -> str:
        """Resolve env://NAME, ${NAME}, and ${NAME:-default}."""
        def look(variable: str, default: str | None = None) -> str:
            value = os.environ.get(variable) or default
            if value is None:
                raise McpError(f"MCP server {self.name}: the environment has no {variable}")
            if variable in os.environ:
                self._secrets.append(value)
            return value

        if text.startswith("env://"):
            return look(text.removeprefix("env://"))
        return VARIABLE.sub(lambda match: look(match[1], match[2]), text)

    def _clean(self, value: Any) -> Any:
        """The kernel does not know these secrets, so remove them here."""
        # A short value, such as "1", is a setting. Its removal would damage ordinary text.
        redactor = Redactor([secret for secret in self._secrets if len(secret) >= 6])
        if isinstance(value, str):
            return redactor.redact(value)
        if isinstance(value, dict):
            return {redactor.redact(key): self._clean(item) for key, item in value.items()}
        return [self._clean(item) for item in value] if isinstance(value, list) else value

    @contextlib.asynccontextmanager
    async def connect(self, http: Mapping[str, Any] | None = None, **options: Any) -> AsyncIterator[Client]:
        """Start or reach the server. http changes the settings of the HTTP client, and options are for the MCP client."""
        self._secrets = []
        values = {key: self._value(str(text)) for key, text in
                  (self._table.get("env") or self._table.get("headers") or {}).items()}
        options = {"read_timeout_seconds": self._timeout_s} | options
        if "command" in self._table:
            parameters = StdioServerParameters(command=self._table["command"], args=self._table.get("args") or [], env=values)
            # The stderr of a server can have secrets and does not go through the redactor.
            with open(os.devnull, "w", encoding="utf-8") as quiet:
                async with Client(stdio_client(parameters, errlog=quiet), **options) as client:
                    yield client
        else:
            url = urlsplit(self._table["url"])
            if values and url.scheme != "https" and not self._insecure and url.hostname not in ("localhost", "127.0.0.1", "::1"):
                raise McpError(f"MCP server {self.name}: headers need https. For your own network, the operator can set"
                               f" allow_insecure_http = true in [plugins.{self._settings}] of policy.toml")
            settings: dict[str, Any] = {"headers": values, "timeout": self._timeout_s} | dict(http or {})
            async with httpx2.AsyncClient(**settings) as web:
                async with Client(streamable_http_client(self._table["url"], http_client=web), **options) as client:
                    yield client

    async def _own(self, ready: "asyncio.Future[Client]") -> None:
        try:
            async with self.connect() as client:
                ready.set_result(client)
                await asyncio.Event().wait()
        except Exception as error:
            error = first(error)
            detail = str(error) if isinstance(error, McpError) else (
                f"MCP server {self.name} did not start: {type(error).__name__}: {error}")
            if not ready.done():
                ready.set_exception(McpError(self._clean(detail)))

    async def _client(self) -> Client:
        if self._ready is None:
            self._ready = asyncio.get_running_loop().create_future()
            self._task = asyncio.create_task(self._own(self._ready))
        try:
            return await asyncio.wait_for(asyncio.shield(self._ready), self._timeout_s)
        except TimeoutError:
            raise McpError(f"MCP server {self.name} did not start in {self._timeout_s} s") from None

    async def tools(self) -> Mapping[str, dict[str, Json]]:
        """Read the list one time. A tool cannot change its schema during a run."""
        async with self._listing:
            if self._tools is None:
                client = await self._client()
                tools: dict[str, dict[str, Json]] = {}
                cursor = None
                try:
                    for _ in range(MAX_PAGES):
                        page = await client.list_tools(cursor=cursor)
                        for tool in page.tools:
                            tools[tool.name] = {"description": tool.description or ""} | dict(tool.input_schema)
                        cursor = page.next_cursor
                        if not cursor:
                            break
                except Exception as error:
                    raise McpError(self._clean(f"MCP server {self.name}: no tool list: {error}")) from None
                self._tools = self._clean(tools)
            return self._tools or {}

    async def call(self, tool: str, args: Mapping[str, Json]) -> Json:
        client = await self._client()
        try:
            result = await client.call_tool(tool, dict(args))
        except MCPError as error:
            message = self._clean(f"MCP tool {self.name}__{tool}: {error.message}")
            raise (BlockedRequest if error.code in NOT_EXECUTED else McpError)(message) from None
        except Exception as error:
            raise McpError(self._clean(f"MCP tool {self.name}__{tool}: {type(error).__name__}: {error}")) from None
        content: list[Any] = [item.model_dump(mode="json", by_alias=True, exclude_none=True) for item in result.content]
        text = "\n".join(item["text"] for item in content if item["type"] == "text")
        if result.is_error:  # the tool ran and failed: the kernel must treat the effect as unknown
            raise McpError(self._clean(f"MCP tool {self.name}__{tool} returned an error: {text}"))
        if result.structured_content is not None:
            answer: Json = self._clean(result.structured_content)
        elif all(item["type"] == "text" for item in content):
            answer = self._clean(text)
        else:
            answer = self._clean(content)
        return answer
