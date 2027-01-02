"""trigger:mcp-events starts a run for a notification of an MCP server. events:mcp gives the events of a run to an MCP server.

A notification is data from outside. It becomes ctx.vars["event"] and has no other effect.
"""

import asyncio
import contextlib
import json
import logging
import random
import re
import signal
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from fnmatch import fnmatchcase
from functools import partial
from typing import Any

import httpx2
from mcp import Client, Method, types
from mcp.client.extension import ClientExtension, NotificationBinding
from mcp.shared.subscriptions import event_to_notification
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import BaseModel, ConfigDict
from unop.contracts import Dispatch, Json
from unop.plugins import PluginError

from . import McpError, McpTools, _Server, first

logging.getLogger("mcp").addHandler(logging.NullHandler())  # else the SDK prints messages of the server, without redaction

UPDATED = "notifications/resources/updated"
LISTS = {f"notifications/{kind}/list_changed": f"{kind}_list_changed" for kind in ("tools", "prompts", "resources")}
EXTENSION = "io.modelcontextprotocol/events"
EXTENDED = ("events/", "notifications/events/", "tasks/", "notifications/tasks/")  # the names of the official extensions
ACTIVE, OCCURRED = "notifications/events/active", "notifications/events/event"
# shortcut: over stdio, the SDK reads a line of any length before this check. Remove this note when the SDK has a limit, as for HTTP (1 MiB)
MAX_EVENT = 64 * 1024  # bytes of JSON
MAX_WAITING = 100
MAX_WAIT_S = 60.0
READ_S = 300.0  # an HTTP stream without one byte in this time is dead
PING_S = 10.0
REPORT_S = 10.0
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]+")

ALIASES = {"approval.requested": ("call.WAITING_APPROVAL",), "step.failed": ("attempt.FAILED_CLEAN", "attempt.FAILED_DIRTY")}
DEFAULT = ("approval.requested", "step.failed", "run.FAILED", "control.kill")
MAX_TEXT = 1500


class _Open(BaseModel):
    model_config = ConfigDict(extra="allow")


class _Stream(BaseModel):
    name: str
    arguments: dict[str, Any]
    cursor: None  # null: start from now


STREAM = Method("events/stream", _Stream, _Open, name_param="name")


class _Extension(ClientExtension):
    """The push mode of the Events extension, and the custom methods that the operator permits."""

    identifier = EXTENSION

    def __init__(self, methods: Sequence[str], handler: Callable[[str, _Open], Awaitable[None]]) -> None:
        self._bindings = [Method(name, _Open).client_binding(partial(handler, name)) for name in methods]

    def notifications(self) -> Sequence[NotificationBinding[Any]]:
        return self._bindings


def _names(key: str, value: Sequence[str]) -> list[str]:
    if isinstance(value, str) or not all(isinstance(item, str) and item for item in value):
        raise ValueError(f"{key} must be a list of texts")
    return list(dict.fromkeys(value))


async def _ignore(method: str, params: _Open) -> None:
    """For the check of a name only."""


def _say(text: str) -> None:
    print(f"mcp-events: {text}", file=sys.stderr, flush=True)


class McpEvents:
    """trigger = "mcp-events" with [plugins.mcp-events]. The constructor starts no server and reads no secret."""

    def __init__(self, *, server: Mapping[str, Any], resources: Sequence[str] = (), methods: Sequence[str] = (),
                 channels: Mapping[str, Mapping[str, Any]] | None = None, interval_s: float = 10, timeout_s: float = 60,
                 allow_insecure_http: bool = False) -> None:
        if not isinstance(interval_s, (int, float)) or not 0.05 <= interval_s <= 86400:
            raise ValueError("interval_s must be between 0.05 and 86400")
        self._resources, self._methods, self._channels = _names("resources", resources), _names("methods", methods), dict(channels or {})
        if not (self._resources or self._methods or self._channels):
            raise ValueError("set resources, methods, or channels in [plugins.mcp-events]")
        if UPDATED in self._methods:
            raise ValueError(f"for {UPDATED}, set resources")
        custom = [name for name in self._methods if name not in LISTS]
        if reserved := [name for name in custom if name.startswith("notifications/events/")]:
            raise ValueError(f"for {reserved[0]}, set channels")
        self._custom = _Extension([*custom, ACTIVE, OCCURRED], self._on_custom)  # it refuses the other methods of the protocol
        self._server = _Server("mcp-events", server, timeout_s, allow_insecure_http, "mcp-events")
        self._http, self._interval_s, self._timeout_s = "url" in server, float(interval_s), timeout_s
        self._waiting: deque[dict[str, Json]] = deque()
        self._wake = asyncio.Event()
        self._stopped = False
        self._connected = False
        self._dropped, self._reported = 0, -REPORT_S
        self._stream: httpx2.Response | None = None  # the last GET stream of an older HTTP server

    async def listen(self, dispatch: Dispatch) -> None:
        """Runs never overlap. SIGTERM stops the server, and the active run comes to its end. A second SIGTERM stops this program."""
        loop = asyncio.get_running_loop()
        receiver = asyncio.create_task(self._receive())
        receiver.add_done_callback(lambda _: self._wake.set())

        def stop() -> None:
            loop.remove_signal_handler(signal.SIGTERM)
            self._stopped = True
            receiver.cancel()

        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):  # Windows, or not the main thread
            loop.add_signal_handler(signal.SIGTERM, stop)
        try:
            while not receiver.done():
                if not self._waiting:
                    self._wake.clear()
                    await self._wake.wait()
                    continue
                start = time.monotonic()
                await dispatch(self._waiting.popleft())
                await asyncio.wait({receiver}, timeout=max(0, start + self._interval_s - time.monotonic()))
        finally:
            with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                loop.remove_signal_handler(signal.SIGTERM)
            self._stopped = True
            receiver.cancel()
            await asyncio.gather(receiver, return_exceptions=True)
        if not receiver.cancelled():
            receiver.result()

    async def _receive(self) -> None:
        """Connect again after a failure. If the first connection fails, stop: a wrong setting must not repeat."""
        failures = 0
        while True:
            start, text = time.monotonic(), "the connection ended"
            try:
                await self._session()
            except Exception as error:
                cause = first(error)
                text = str(cause) if isinstance(cause, McpError) else f"{type(cause).__name__}: {cause}"
            if self._stopped:  # an error of the cleanup must not hide the stop. Task.cancelling() of Python 3.12 is also true after a lost connection
                return
            text = CONTROL.sub(" ", str(self._server._clean(text)))[:500]
            if not self._connected:
                raise PluginError(f"mcp-events: {text}")
            if time.monotonic() - start >= MAX_WAIT_S:
                failures = 0
            wait = min(2.0 ** failures, MAX_WAIT_S) * random.uniform(0.5, 1)
            failures = min(failures + 1, 10)
            _say(f"{text}. The next try is in {wait:.1f} s. Events of this time are lost")
            await asyncio.sleep(wait)

    async def _session(self) -> None:
        """One connection with its subscriptions. It ends with an error, or when the task stops."""
        modern = True

        async def handle(message: object) -> None:
            if isinstance(message, Exception):
                self._drop("a message is not valid")
            elif not modern and isinstance(message, (types.ResourceUpdatedNotification, types.ToolListChangedNotification,
                                                     types.PromptListChangedNotification, types.ResourceListChangedNotification)):
                self._on_standard(message)

        async def note(response: httpx2.Response) -> None:
            if response.request.method == "GET":
                self._stream = response
                self._connected = self._connected or response.is_success

        self._stream = None
        http = {"timeout": httpx2.Timeout(self._timeout_s, read=max(READ_S, self._timeout_s)), "event_hooks": {"response": [note]}}
        async with self._server.connect(http, message_handler=handle, extensions=[self._custom]) as client:
            modern = client.protocol_version in MODERN_PROTOCOL_VERSIONS
            if self._channels and not (modern and EXTENSION in (client.server_capabilities.extensions or {})):
                raise McpError(f"channels need a server with the extension {EXTENSION}")
            if modern:
                async with asyncio.TaskGroup() as group:
                    for name, arguments in self._channels.items():
                        group.create_task(self._channel(client, name, arguments))
                    if self._resources or self._methods:
                        group.create_task(self._subscribe(client))
            else:
                for uri in self._resources:
                    await client.session.send_request(
                        types.SubscribeRequest(params=types.SubscribeRequestParams(uri=uri)), types.EmptyResult)
                self._connected = self._connected or not self._http  # over HTTP, note() sees the stream
                await self._watch(client)

    async def _subscribe(self, client: Client) -> None:
        """subscriptions/listen of protocol 2026-07-28."""
        async with client.listen(resource_subscriptions=self._resources,
                                 **{field: method in self._methods for method, field in LISTS.items()}) as stream:
            refused = [method for method, field in LISTS.items() if method in self._methods and not getattr(stream.honored, field)]
            refused += [uri for uri in self._resources if uri not in (stream.honored.resource_subscriptions or ())]
            if refused:
                raise McpError(f"the server does not send events for {', '.join(refused)}")
            self._connected = True
            async for event in stream:
                self._on_standard(event_to_notification(event, {}))
        raise McpError("the server closed the stream")

    async def _channel(self, client: Client, name: str, arguments: Mapping[str, Any]) -> None:
        """events/stream of the Events extension. The answer comes at the end of the stream.

        shortcut: no cursor and no x-mcp-header arguments. Add events/list and stored cursors when lost events matter.
        """
        await client.request(STREAM, _Stream(name=name, arguments=dict(arguments), cursor=None), read_timeout_seconds=float("inf"))
        raise McpError(f"the server closed the channel {name}")

    async def _watch(self, client: Client) -> None:
        """For protocol 2025-11-25 and earlier. The SDK does not say that a connection ended, or that it opens no more GET streams."""
        quiet = False
        while True:
            await asyncio.sleep(PING_S)
            await client.session.send_request(types.PingRequest(), types.EmptyResult)
            closed = self._http and (self._stream is None or self._stream.is_closed or not self._stream.is_success)
            if closed and quiet:
                raise McpError("the server has no open stream for notifications")
            quiet = closed

    def _on_standard(self, notification: BaseModel) -> None:
        message = notification.model_dump(mode="json", by_alias=True, exclude_none=True)
        method, params = message["method"], message.get("params") or {}
        if method == UPDATED:
            uri = params["uri"]
            wanted = any(uri == item or uri.startswith(item.rstrip("/") + "/") for item in self._resources)  # a part of a resource is permitted
        else:
            wanted = method in self._methods
        if wanted:
            self._push(method, params, merge=True)

    async def _on_custom(self, method: str, params: _Open) -> None:
        values = params.model_dump(mode="json")
        if method == ACTIVE:
            self._connected = True
        elif method != OCCURRED or values.get("name") in self._channels:
            self._push(method, values, merge=False)

    def _push(self, method: str, params: dict[str, Any], merge: bool) -> None:
        """merge: the notification only says that something changed, thus one that waits is sufficient."""
        params.pop("_meta", None)  # it belongs to the connection
        event: dict[str, Json] = {"method": method, "params": self._server._clean(params)}
        try:
            size = len(json.dumps(event, allow_nan=False).encode())
        except ValueError:
            return self._drop("a message is not valid")
        if size > MAX_EVENT:
            return self._drop(f"an event has more than {MAX_EVENT} bytes")
        if merge and event in self._waiting:
            return
        if len(self._waiting) >= MAX_WAITING:
            return self._drop(f"{MAX_WAITING} events wait for a run")
        self._waiting.append(event)
        self._wake.set()

    def _drop(self, reason: str) -> None:
        """A flood must not fill the log."""
        self._dropped += 1
        if time.monotonic() - self._reported >= REPORT_S:
            _say(f"dropped {self._dropped}: {reason}")
            self._dropped, self._reported = 0, time.monotonic()


class McpSink(McpTools):
    """events = ["mcp"] with [plugins.mcp.sink]. The event is the arguments of one tool call, or the params of one custom notification."""

    def __init__(self, **settings: Any) -> None:
        super().__init__(**settings)
        self._select(**self._sink)

    def _select(self, *, server: str = "", tool: str = "", notification: str = "", events: Sequence[str] = DEFAULT) -> None:
        if not server or bool(tool) == bool(notification):
            raise ValueError("set server and one of tool and notification in [plugins.mcp.sink]")
        self._to, self._tool, self._events = server, tool, _names("events", events)
        self._notification = Method(notification, _Open)
        if notification:
            try:
                _Extension([notification], _ignore)  # the SDK refuses each method of the protocol
            except ValueError:
                raise ValueError(f"{notification} is a method of the protocol. Set a custom notification") from None
            if notification.startswith(EXTENDED):
                raise ValueError(f"{notification} is a method of an extension. Set a custom notification")

    async def emit(self, seq: int, event_type: str, payload: Mapping[str, Json]) -> None:
        if not any(event_type in ALIASES.get(name, ()) or fnmatchcase(event_type, name) for name in self._events):
            return
        server = self._load().get(self._to)
        if server is None:
            raise McpError(f"no MCP server {self._to}")
        client = await server._client()  # it reads the secrets that _clean removes
        name = next((alias for alias, kinds in ALIASES.items() if event_type in kinds), event_type)
        request = payload.get("request")
        # Only the operation and the target: the arguments can have personal data, and they stay in the journal.
        action = f"{request['op']} {request['target']}" if isinstance(request, dict) else None
        found = {key: payload.get(key) for key in ("run_id", "workflow", "step", "approval", "error", "at")} | {"action": action}
        event = {key: value[:MAX_TEXT] if isinstance(value, str) else value for key, value in server._clean(found).items()}
        event = {"event": name, "seq": seq, **event}
        if self._tool:
            await server.call(self._tool, event)
            return
        try:
            await client.notify(self._notification, _Open(**event))
            # The SDK sends in sequence. The answer to this request shows that the notification went out before the program ends.
            if client.protocol_version in MODERN_PROTOCOL_VERSIONS:
                await client.session.send_discover(client.protocol_version)
            else:
                await client.session.send_request(types.PingRequest(), types.EmptyResult)
        except Exception as error:
            raise McpError(server._clean(f"MCP notification {self._notification.name}: {type(error).__name__}: {error}")) from None
