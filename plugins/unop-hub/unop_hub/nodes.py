"""Client of one unop-daemon, and the operator file ~/.config/unop/hub.toml.

All data from a node is untrusted: the size, the time, the form, and each value have a limit.
"""

import contextlib
import http.client
import json
import math
import re
import socket
import threading
import time
import tomllib
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Literal, NamedTuple
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from unop.defaults.secrets import LocalSecretProvider, Redactor
from unop_ui import tls
from unop_ui.assets import Ui
from unop_ui.users import LONGEST_S

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
MAX_REPLY = 8 * 1024 * 1024
MAX_STREAM = 64 * 1024 * 1024
MAX_RUNS = 500  # the maximum that a node returns
READ_S = 5.0
ACTION_S = 30.0  # a node can wait 20 s for the start of a run
REFRESH_S = 3.0
ENDED = {"run.SUCCEEDED", "run.FAILED", "run.ROLLED_BACK", "run.ROLLBACK_FAILED"}
ID = re.compile(r"[A-Za-z0-9-]{1,80}", re.A)
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}", re.A)  # of a workspace
MAX_WORKSPACES = 100
STOP_ALL = "/api/workspaces/kill-all"  # each workspace of a server


class HubError(Exception):
    """An operator file is not safe or not valid."""


class NodeError(Exception):
    """The node gave no usable answer. sent: it could have received the request."""

    def __init__(self, message: str, *, sent: bool = True) -> None:
        super().__init__(message)
        self.sent = sent


class Exchange(NamedTuple):
    reply: http.client.HTTPResponse
    sock: socket.socket
    token: str
    expired: threading.Event


class Event(NamedTuple):
    seq: int
    run_id: str
    type: str
    at: float


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class NodeTable(Strict):
    kind: Literal["server", "hub"] = "server"  # hub: a unop-hub with its own servers, see federation.py
    mode: Literal["direct", "outbound"] = "direct"  # outbound: the node calls the hub, see channel.py
    url: str = ""
    token_ref: str
    tls_ca: str = ""  # CA file for a private certificate of the server
    tls_cert: str = ""  # certificate and key of this caller, for mTLS
    tls_key: str = ""
    command_ttl_s: int = Field(default=300, gt=0, le=86400)


class Config(Strict):
    host: str = "127.0.0.1"
    allowed_hosts: list[str] = []  # names of a proxy for the addresses /node/ only
    console_hosts: list[str] = []  # names of a proxy for the page and the API
    nodes: dict[str, NodeTable] = {}
    ui_dir: str = ""  # files that replace the files of the page, relative to ~/.config/unop
    ui: Ui = Ui()
    users: dict[str, Any] = {}  # [users.<name>]: a plugin with the ID access:users reads it
    access: dict[str, Any] = {}  # [access.oidc] and [access.proxy]: the same plugin reads it
    session_max_s: int = Field(default=LONGEST_S, ge=60, le=2592000)  # the maximum life of a lease of a laptop, and the life of a sign-in on the page
    metrics_token_ref: str = ""  # env://NAME or file:///path: a token that opens GET /metrics only
    sql_root: str = ""  # permit read-only SQL from the page on the journal of this workspace. Empty: refuse


def directory() -> Path:
    return Path.home() / ".config/unop"


def reject_constant(text: str) -> Any:
    raise ValueError(text)  # NaN and Infinity are not JSON, and a browser refuses them


def base(space: Mapping[str, Any]) -> str:
    return "/api" if space["default"] else f"/api/workspaces/{space['name']}"


def _spaces(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not 0 < len(value) <= MAX_WORKSPACES or not all(
            isinstance(item, dict) and isinstance(item.get("name"), str) and NAME.fullmatch(item["name"])
            and isinstance(item.get("default"), bool) for item in value) \
            or sum(item["default"] for item in value) != 1 or len({item["name"] for item in value}) != len(value):
        raise NodeError("the list of workspaces has a wrong form")
    return value


def survey(get: Callable[[str], Any]) -> list[dict[str, Any]]:
    """Read each workspace of a server: its state, its runs, and its open approvals."""
    return [{"name": space["name"], "default": space["default"], "halted": space.get("halted") is True,
             "runs": get(f"{base(space)}/runs?limit={MAX_RUNS}"), "approvals": get(f"{base(space)}/approvals")}
            for space in _spaces(get("/api/workspaces"))]


class Node:
    peer, me = "the node", "the hub"  # words for the messages

    def __init__(self, name: str, table: NodeTable) -> None:
        self.name, self.url, self._ref = name, table.url, table.token_ref
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name, re.A):
            raise HubError(f"node {name!r}: use lowercase letters, digits, - and _")
        if table.token_ref.partition("://")[0] not in ("env", "file"):
            raise HubError(f"node {name}: token_ref must be env://NAME or file:///path")
        self._address(table.url)
        try:
            self._secure = tls.client(table.tls_ca, table.tls_cert, table.tls_key) if table.tls_ca or table.tls_cert else None
        except tls.TlsError as error:
            raise HubError(f"node {name}: {error}") from None
        self._refresh = threading.Event()
        self._closed = False
        self._spans: dict[str, dict[str, tuple[float | None, float | None]]] = {}  # for each workspace
        self._seq: dict[str, int] = {}
        self._spans_lock = threading.Lock()
        self.last_answer: float | None = None
        self.error: str | None = "no answer yet"
        self.workspaces: list[dict[str, Any]] = []
        self.runs: list[dict[str, Any]] = []
        self.approvals: list[dict[str, Any]] = []

    def _address(self, url: str) -> None:
        name = self.name
        try:
            parts = urlsplit(url)
            self._host, self._port, self._tls = parts.hostname or "", parts.port, parts.scheme == "https"
        except ValueError as error:
            raise HubError(f"node {name}: the url is not valid") from error
        if parts.scheme not in ("http", "https") or not self._host or "@" in parts.netloc or parts.path not in ("", "/") \
                or parts.query or parts.fragment:
            raise HubError(f"node {name}: the url must be https://host:port without a path or a password")
        if not self._tls and self._host not in LOOPBACK:
            raise HubError(f"node {name}: https is necessary, because {self._host} is not this computer")

    # HTTP.

    def token(self) -> str:
        """Read the token for one request. The hub does not keep it."""
        try:
            value = LocalSecretProvider().resolve(self._ref, origin=self.url)
        except (LookupError, OSError, ValueError):
            raise NodeError(f"the token of this node is not available on {self.me}", sent=False) from None
        if not re.fullmatch(r"[\x21-\x7e]+", value):  # http.client puts a bad value in its error message
            raise NodeError("the token of this node is not valid", sent=False)
        return value

    @contextlib.contextmanager
    def _exchange(self, method: str, path: str, body: Any, seconds: float) -> Iterator[Exchange]:
        """Send one request. After the deadline, cut the connection: one byte at a time never reaches a socket timeout.

        shortcut: the operating system limits the DNS time, and a TLS handshake has a limit for each read only. If a node
        abuses this, connect in a child process.
        """
        token = self.token()
        wait = min(READ_S, seconds)
        connection = http.client.HTTPSConnection(self._host, self._port, timeout=wait, context=self._secure) if self._tls \
            else http.client.HTTPConnection(self._host, self._port, timeout=wait)
        expired, sent = threading.Event(), False
        timer = None
        try:
            connection.connect()
            sock = connection.sock  # http.client forgets it if the reply has no length

            def stop() -> None:
                expired.set()
                with contextlib.suppress(OSError):
                    socket.socket.shutdown(sock, socket.SHUT_RDWR)

            timer = threading.Timer(seconds, stop)
            timer.daemon = True
            timer.start()
            sock.settimeout(seconds)
            sent = True
            connection.request(method, path, None if body is None else json.dumps(body).encode(),
                               {"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            yield Exchange(connection.getresponse(), sock, token, expired)
        except (OSError, http.client.HTTPException) as error:
            raise NodeError("no answer in time" if expired.is_set() else self._reason(error), sent=sent) from None
        finally:
            if timer:
                timer.cancel()
            connection.close()

    @staticmethod
    def _reason(error: Exception) -> str:
        """Fixed words: the text of the exception can have data from the node."""
        match error:
            case ConnectionRefusedError():
                return "the connection was refused"
            case TimeoutError():
                return "no answer in time"
            case socket.gaierror():
                return "the host name was not found"
            case OSError() if "CERTIFICATE" in str(error):
                return "the TLS certificate is not valid"
        return "the connection was lost or the answer is not HTTP"

    def call(self, method: str, path: str, body: Any = None, *, seconds: float = READ_S) -> tuple[int, Any]:
        """Return the status and the JSON value. Never follow a redirect."""
        with self._exchange(method, path, body, seconds) as (reply, _, token, expired):
            raw = reply.read(MAX_REPLY + 1)
        if expired.is_set():
            raise NodeError("no answer in time")
        self._check(reply.status)
        if len(raw) > MAX_REPLY:
            raise NodeError("the answer is too large")
        try:
            text = Redactor([token]).redact(raw.decode())
            return reply.status, json.loads(text, parse_constant=reject_constant)
        except (ValueError, RecursionError):
            raise NodeError("the answer is not valid JSON") from None

    def _check(self, status: int) -> None:
        if 300 <= status < 400:
            raise NodeError(f"{self.peer} sent a redirect. {self.me.capitalize()} does not follow it")
        if status in (401, 403, 421):
            raise NodeError(f"{self.peer} refused {self.me} (status {status}). Check the token and allowed_hosts")

    def get(self, path: str, *, seconds: float = READ_S) -> Any:
        status, value = self.call("GET", path, seconds=seconds)
        if status != 200:
            raise NodeError(f"{self.peer} answered with status {status}")
        return value

    # Reads.

    def canonical(self, path: Sequence[str]) -> list[str]:
        """workspaces/<name>/<rest> of the default workspace is <rest>. Thus each workspace has one address."""
        if path[:1] == ["workspaces"] and len(path) > 2 and path[1] == self.default():
            return list(path[2:])
        return list(path)

    def default(self) -> str:
        return next((str(space["name"]) for space in self.workspaces if space["default"]), "default")

    def list_workspaces(self) -> list[dict[str, Any]]:
        return _spaces(self.get("/api/workspaces"))

    def list_runs(self, space: Mapping[str, Any]) -> list[dict[str, Any]]:
        return self._runs(self.get(f"{base(space)}/runs?limit={MAX_RUNS}"), space["name"])

    def _runs(self, rows: Any, workspace: str, node: str = "") -> list[dict[str, Any]]:
        if not isinstance(rows, list):
            raise NodeError("the list of runs has a wrong form")
        for row in rows:
            time_ = row.get("created_at") if isinstance(row, dict) else None
            if not isinstance(time_, (int, float)) or isinstance(time_, bool) or not 0 <= time_ < 1e11 \
                    or not all(isinstance(row.get(key), str) for key in ("run_id", "workflow", "state")) \
                    or not ID.fullmatch(row["run_id"]):
                raise NodeError("the list of runs has a wrong form")
        return [{key: row[key] for key in ("run_id", "workflow", "state", "created_at")} | metrics(row) | {"failed_steps": failed_steps(row), "node": node or self.name, "workspace": workspace} for row in rows]

    def run(self, run_id: str, workspace: str | None = None, *, seconds: float = READ_S) -> dict[str, Any]:
        name = workspace or self.default()
        value = self.get("/".join(["/api", *self.canonical(["workspaces", name, "runs", run_id])]), seconds=seconds)
        if not isinstance(value, dict) or not all(
                isinstance(value.get(key), list) and all(isinstance(item, dict) for item in value[key])
                for key in ("steps", "approvals")):
            raise NodeError("the run has a wrong form")
        return value | {"node": self.name, "workspace": name, "run_id": run_id}

    def _approvals(self, rows: Any, workspace: str, node: str = "") -> list[dict[str, Any]]:
        if not isinstance(rows, list) or not all(
                isinstance(row, dict) and isinstance(row.get("request"), dict)
                and all(isinstance(row.get(key), str) and ID.fullmatch(row[key]) for key in ("approval_id", "run_id"))
                for row in rows):
            raise NodeError("the list of approvals has a wrong form")
        keys = ("approval_id", "run_id", "workflow", "step", "request", "undo", "expires_at", "says", "gates")
        return [{key: row.get(key) for key in keys} | {"node": node or self.name, "workspace": workspace} for row in rows]

    def refresh(self) -> None:
        """Read the runs and the open approvals. Keep the last good data if the node does not answer."""
        try:
            self._keep(survey(self.get))
        except NodeError as error:
            self.error = str(error)

    def _keep(self, value: Any) -> None:
        spaces, runs, approvals = _spaces(value), [], []
        for space in spaces:
            runs += self._runs(space.get("runs"), space["name"])
            approvals += self._approvals(space.get("approvals"), space["name"])
        self.workspaces = [{"name": space["name"], "default": space["default"], "halted": space.get("halted") is True} for space in spaces]
        self.runs, self.approvals = runs, approvals
        self._good()

    def _good(self) -> None:
        self.last_answer, self.error = time.time(), None

    def status(self) -> dict[str, Any]:
        return {"name": self.name, "kind": "server", "hub": None, "mode": "direct", "url": self.url, "reachable": self.error is None, "error": self.error,
                "last_answer": self.last_answer, "halted": any(space["halted"] for space in self.workspaces),
                "workspaces": self.workspaces, "runs": len(self.runs), "approvals": len(self.approvals)}

    def rows(self) -> list[dict[str, Any]]:
        return [self.status()]

    def follow(self) -> None:
        """Refresh in a thread of this node. Thus a slow node delays no other node and no page."""
        while not self._closed:
            self._refresh.clear()
            self.refresh()
            self._refresh.wait(REFRESH_S)

    def wake(self) -> None:
        self._refresh.set()

    def close(self) -> None:
        self._closed = True
        self.wake()

    def spans(self, space: Mapping[str, Any], seconds: float) -> tuple[Mapping[str, tuple[float | None, float | None]], bool]:
        """Map each run to its start and its last end, from the events. False: the node has more events."""
        with self._spans_lock:
            name = space["name"]
            events, complete = self.events(self._seq.get(name, 0), seconds, base(space))
            spans = self._spans.setdefault(name, {})
            for seq, run_id, type_, at in events:
                self._seq[name] = max(self._seq.get(name, 0), seq)
                start, end = spans.get(run_id, (None, None))
                spans[run_id] = at if start is None else start, at if type_ in ENDED else end
            return dict(spans), complete

    def events(self, after: int, seconds: float, base: str = "/api") -> tuple[list[Event], bool]:
        """Read the event stream. It has no end mark. A silence of 1 s is the end, because a node sends new events each 0.3 s."""
        found: list[Event] = []
        with self._exchange("GET", f"{base}/events?after={after}", None, seconds) as (reply, sock, _, expired):
            if reply.status != 200:
                raise NodeError(f"{self.peer} answered with status {reply.status}")
            sock.settimeout(1.0)
            size = 0
            try:
                while size < MAX_STREAM and (line := reply.readline(MAX_REPLY)):
                    size += len(line)
                    if line.startswith(b"data: "):
                        value = json.loads(line[6:], parse_constant=reject_constant)
                        if not isinstance(value, dict) or value.keys() != {"halted"}:  # not a status event
                            found.append(event(value["seq"], value["run_id"], value["type"], value["at"]))
                return found, False  # the size limit, the deadline, or the node closed the stream
            except TimeoutError:
                return found, not expired.is_set()
            except (KeyError, TypeError, ValueError, RecursionError):
                raise NodeError("the event stream is not valid") from None


def event(seq: Any, run_id: Any, type_: Any, at: Any) -> Event:
    if type(seq) is not int or not isinstance(run_id, str) or not isinstance(type_, str) or type(at) not in (int, float):
        raise ValueError("wrong event")
    return Event(seq, run_id, type_, at)


def settings() -> Config:
    path = directory() / "hub.toml"
    try:
        return Config.model_validate(tomllib.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        raise HubError(f"{path} does not exist. It needs [nodes.<name>] with token_ref, and with url or mode") from None
    except ValidationError as error:
        first = error.errors()[0]
        raise HubError(f"{path}: {'.'.join(map(str, first['loc']))}: {first['msg']}") from None
    except (OSError, ValueError) as error:
        raise HubError(f"{path}: {error}") from error


def each[T](nodes: Sequence[Node], work: Callable[[Node], T]) -> list[T | NodeError]:
    """Do the work on all nodes at the same time. An error of one node is its result."""
    def safe(node: Node) -> T | NodeError:
        try:
            return work(node)
        except NodeError as error:
            return error

    if not nodes:
        return []
    with ThreadPoolExecutor(min(len(nodes), 64)) as pool:
        return list(pool.map(safe, nodes))


def metrics(row: Mapping[str, Any]) -> dict[str, Any]:
    """The latency and the tokens of a run or a step. A node with an older version does not send them."""
    numbers = {name: row.get(name) for name in ("started_at", "ended_at", "duration_ms", "wait_ms", "exec_ms", "input_tokens", "output_tokens")}
    model = row.get("reported_model")
    return {name: value if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 1e15 else None
            for name, value in numbers.items()} | {"reported_model": model if isinstance(model, str) else None}


def failed_steps(row: Mapping[str, Any]) -> dict[str, int]:
    """For each step: the attempts that failed. A node with an older version does not send them."""
    found = row.get("failed_steps")
    return {} if not isinstance(found, dict) else {step[:200]: count for step, count in list(found.items())[:200] if type(count) is int and 0 < count < 1e9}


def finite(value: float) -> float:
    return round(value, 3) if math.isfinite(value) else 0.0
