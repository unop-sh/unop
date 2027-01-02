"""HTTP server of the hub, and the commands 'query' and 'sql'."""

import argparse
import contextlib
import json
import os
import re
import secrets
import select
import signal
import socket
import sqlite3
import ssl
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from unop.defaults.secrets import Redactor
from unop_ui import metrics, tls, users
from unop_ui.assets import PLUGINS, AssetError, Assets, File

from . import channel, openapi, query, sql
from .federation import HubNode
from .fleet import Fleet
from .nodes import ACTION_S, ID, MAX_REPLY, NAME, STOP_ALL, Config, HubError, Node, NodeError, NodeTable, directory, each, reject_constant, settings
from .slots import Slots, Waiting

UI = Path(__file__).parent / "ui"
MAX_BODY = 1024 * 1024
MAX_CLIENTS = 128  # browsers, programs, and hubs. An outbound node has its own places: MAX_CALLS in channel.py
MAX_NEW = 512  # connections without a complete request. After that, the oldest one ends
SQL_ROWS = 1000
SQL_S = 5.0
HEADERS = {
    "Content-Security-Policy": "default-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin", "Cache-Control": "no-store"}
OPEN = {"RUNNING", "WAITING_APPROVAL", "PAUSED", "NEEDS_OPERATOR", "ROLLBACK_FAILED"}
USER = r"[A-Za-z0-9][A-Za-z0-9._@+|:='-]{0,255}"  # as in unop-daemon
LOST = "The hub does not know if the node did the action"


class Refuse(Exception):
    def __init__(self, status: int, message: str, **headers: str) -> None:
        super().__init__(message)
        self.status, self.headers = status, headers


BUSY = "too many requests at the same time. Send it again after 1 second"


def token() -> str:
    """Return the token of the hub. Create it at the first start."""
    path = directory() / "hub.token"
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        if path.stat().st_mode & 0o077:
            raise HubError(f"other users can read {path}. Use chmod 600, or delete it to get a new token") from None
        value = path.read_text(encoding="utf-8").strip()
        if len(value) < 32:
            raise HubError(f"{path} has no valid token. Delete it to get a new token") from None
        return value
    value = secrets.token_urlsafe(32)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(value + "\n")
    return value


def permitted(path: Sequence[str], body: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Return the address on the node and the body with the known keys only. All other actions are refused."""
    match list(path):
        case ["runs"]:
            return "/api/runs", {key: body[key] for key in ("path", "vars", "dry_run", "fixtures") if key in body}
        case ["runs", run_id, "fork"] if ID.fullmatch(run_id):
            return f"/api/runs/{run_id}/fork", {"from": body.get("from")}
        case ["runs", run_id, ("resume" | "replay" | "rollback" | "kill" | "pause") as action] if ID.fullmatch(run_id):
            return f"/api/runs/{run_id}/{action}", {}
        case ["runs", run_id, "steer"] if ID.fullmatch(run_id):
            return f"/api/runs/{run_id}/steer", {"message": body.get("message")}
        case ["runs", run_id, "settle"] if ID.fullmatch(run_id):
            return f"/api/runs/{run_id}/settle", {"calls": body.get("calls")}
        case ["approvals", approval_id] if ID.fullmatch(approval_id):
            return f"/api/approvals/{approval_id}", {"grant": body.get("grant")}
        case [("kill-all" | "rearm") as action]:
            return f"/api/{action}", {}
        case ["workspaces", "kill-all"]:
            return STOP_ALL, {}
        case ["workspaces", name, *rest] if NAME.fullmatch(name) and rest and rest[0] != "workspaces":
            address, values = permitted(rest, body)
            return f"/api/workspaces/{name}{address.removeprefix('/api')}", values
    raise LookupError("no such address")


def _of_file(node: Node, path: str, filters: Mapping[str, str]) -> Any:
    status, value = node.call("GET", f"{path}?{urlencode({'path': filters.get('path', '')})}", seconds=ACTION_S)
    if status != 200:  # the reason is important: for example, the manifest is not valid
        raise Refuse(status if status in (404, 409, 429) else 502, str(value.get("error")) if isinstance(value, dict) else f"status {status}")
    return value


class Server(tls.TlsServer, ThreadingHTTPServer):
    daemon_threads = True
    server_bind = TCPServer.server_bind  # HTTPServer also looks up the name of the computer: without reverse DNS, that can take 35 s

    def __init__(self, port: int, nodes: Sequence[Node], token_: str, config: Config) -> None:
        self.gate = users.Gate(token_, config.users, "unop-hub/cookie/v1", config.access, path=directory() / "hub_sessions.db", longest=config.session_max_s, metrics_ref=config.metrics_token_ref)
        self.assets = Assets(UI, ui_dir=config.ui_dir, base=directory(), **dict(config.ui))
        self.sql_root = directory() / Path(config.sql_root).expanduser() if config.sql_root else None
        self.address_family = socket.AF_INET6 if ":" in config.host else socket.AF_INET
        super().__init__((config.host, port), Handler)
        self.port = int(self.server_address[1])
        self.nodes = {node.name: node for node in nodes}
        self.token = token_
        self.gate.name = self.cookie = f"unop_hub_{self.port}"
        self.redactor = Redactor(self.gate.secrets())
        self.hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}", f"[{config.host}]:{self.port}" if ":" in config.host else f"{config.host}:{self.port}", *config.console_hosts}
        self.node_hosts = self.hosts | set(config.allowed_hosts)
        self.id = secrets.token_hex(8)  # a hub above finds a circle with it
        for node in nodes:
            if isinstance(node, HubNode):
                node.own = self.id
        self.fleet = Fleet(nodes)
        self.clients, self._new = Slots(MAX_CLIENTS), Waiting(MAX_NEW)
        self._mine = threading.local()  # the connection of this thread, and the group that it uses

    def process_request(self, request: Any, client_address: Any) -> None:
        self._new.add(id(request), request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._new.remove(id(request))
            raise

    def wrapped(self, request: Any, secure: ssl.SSLSocket) -> None:
        self._new.add(id(request), secure)

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        self._mine.key, self._mine.slots = id(request), None
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._new.remove(id(request))
            if self._mine.slots:
                self._mine.slots.give()

    def move(self, slots: Slots) -> None:
        """The request is known now, thus its connection goes to its own group."""
        if not slots.take():
            raise Refuse(503, BUSY, Retry_After="1")
        self._mine.slots = slots
        self._new.remove(self._mine.key)

    def find(self, name: str) -> Node:
        """web-1 is a server of this hub. emea.web-1 is the server web-1 of the hub emea."""
        head, _, below = name.partition(".")
        node = self.nodes.get(head)
        if below:
            node = node.member(below) if isinstance(node, HubNode) else None
        if node is None:
            raise LookupError("no such node")
        return node

    def rows(self) -> list[dict[str, Any]]:
        return [row for node in self.nodes.values() for row in node.rows()]

    def handle_error(self, request: Any, client_address: Any) -> None:
        error = sys.exception()
        if not isinstance(error, OSError):  # the client closed the connection
            print(f"unop-hub: {type(error).__name__}", file=sys.stderr)


class Handler(BaseHTTPRequestHandler):
    """One request for each connection (HTTP/1.0)."""

    server: Server
    timeout = 10
    server_version = "unop-hub"
    sys_version = ""
    _caller: users.Caller

    def log_message(self, format: str, *args: Any) -> None: ...

    def do_GET(self) -> None:
        self._handle(self._get)

    def do_POST(self) -> None:
        self._handle(self._post)

    def do_DELETE(self) -> None:
        self._handle(self._delete)

    def _handle(self, route: Callable[[], None]) -> None:
        try:
            hosts = self.server.node_hosts if self.path.startswith("/node/") else self.server.hosts
            if self.headers.get("Host") not in hosts:
                raise Refuse(421, "the Host header is not permitted")
            if not self.path.startswith("/node/"):
                self.server.move(self.server.clients)
            route()
        except Refuse as error:
            if error.status == 503 and re.fullmatch(r"\d{1,5}", self.headers.get("Content-Length") or "", re.A):
                self.rfile.read(int(self.headers["Content-Length"]))  # a close with unread data resets the connection
            self._json({"error": str(error)}, error.status, **error.headers)
        except users.Denied as error:
            self._json({"error": str(error)}, error.status)
        except query.QueryError as error:
            self._json({"error": str(error)}, 400)
        except LookupError as error:
            self._json({"error": str(error.args[0])}, 404)
        except NodeError as error:
            self._json({"error": str(error)}, 502)

    def _send(self, body: bytes, type_: str, status: int = 200, **headers: str) -> None:
        self.send_response(status)
        for name, value in {**HEADERS, "Content-Type": type_, "Content-Length": str(len(body)),
                            **{key.replace("_", "-"): value for key, value in headers.items()}}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, value: Any, status: int = 200, **headers: str) -> None:
        # ASCII: a node can send a lone surrogate, which has no UTF-8 form and would stop the full answer.
        self._send(json.dumps(self.server.redactor.clean(value)).encode(), "application/json", status, **headers)

    def _authorize(self) -> str | None:
        """Return the name of the user, if there are users. The access plugin knows the users. This server knows only their names."""
        self._caller = self.server.gate.identify(self)
        who = self.server.gate.user(self._caller)
        return str(who.name) if who else None

    def _origin(self) -> None:
        origin = self.headers.get("Origin")
        if origin is not None and origin not in (f"http://{self.headers['Host']}", f"https://{self.headers['Host']}"):
            raise Refuse(403, "the Origin header is not permitted")

    def _sessions(self, path: str, body: Mapping[str, Any]) -> None:
        status, value = self.server.gate.answer(self._caller, self.command, path, body)
        self._json(value, status)

    def _delete(self) -> None:
        self._origin()
        self._authorize()
        self._sessions(urlsplit(self.path).path, {})

    def _body(self, maximum: int = MAX_BODY, clean: Callable[[str], str] = str) -> dict[str, Any]:
        length = self.headers.get("Content-Length") or "0"
        if self.headers.get("Transfer-Encoding") or not re.fullmatch(r"\d{1,12}", length, re.A):
            raise Refuse(411, "Content-Length is necessary")
        if int(length) > maximum:
            raise Refuse(413, f"the maximum body is {maximum} bytes")
        try:
            value = json.loads(clean((self.rfile.read(int(length)) or b"{}").decode()), parse_constant=reject_constant)
        except (ValueError, RecursionError):
            value = None
        if not isinstance(value, dict):
            raise Refuse(400, "the body must be a JSON object")
        return value

    def _get(self) -> None:
        url = urlsplit(self.path)
        if url.path == "/metrics":
            if not self.server.gate.scrapes(self):
                self._authorize()
            return self._send(self.server.redactor.redact(metrics.render(self.server.fleet.metrics(self.server.clients, self.server.gate.laptops()))).encode(), metrics.TYPE)
        if not url.path.startswith("/api/"):
            return self._static(url.path)
        self._authorize()
        if url.path == users.SESSIONS:
            return self._sessions(url.path, {})
        nodes = list(self.server.nodes.values())
        match url.path.split("/")[2:]:
            case ["ui"]:
                self._json(self.server.gate.page(self._caller, self, self.server.assets.describe()) | {"sql": self.server.sql_root is not None})
            case ["openapi.json"]:
                self._json(openapi.build(self.server.cookie))
            case ["nodes"]:
                self._json(self.server.rows())
            case ["runs"]:
                self._json(sorted((run for node in nodes for run in node.runs), key=lambda run: -run["created_at"]))
            case ["approvals"]:
                self._json([item for node in nodes for item in node.approvals])
            case ["fleet"]:
                self._json(self._fleet(dict(parse_qsl(url.query)).get("limit", "500")))
            case ["nodes", name, *rest]:
                self._json(self._read(self.server.find(name), rest, dict(parse_qsl(url.query))))
            case ["query"]:
                pairs = parse_qsl(url.query, keep_blank_values=True)
                if len({key for key, _ in pairs}) != len(pairs):
                    raise query.QueryError("a filter is present two times")
                self._json(query.run(nodes, dict(pairs)))
            case _:
                raise LookupError("no such address")

    def _fleet(self, limit: str) -> dict[str, Any]:
        """The state of all servers in one answer, for the page and for a hub above this one."""
        if not re.fullmatch(r"\d{1,5}", limit, re.A):
            raise Refuse(400, "limit must be a number")
        nodes = self.server.nodes.values()
        runs = sorted((run for node in nodes for run in node.runs), key=lambda run: -run["created_at"])
        return {"id": self.server.id, "nodes": self.server.rows(), "approvals": [item for node in nodes for item in node.approvals],
                "runs": runs[:int(limit)] + [run for run in runs[int(limit):] if run["state"] in OPEN]}

    @staticmethod
    def _read(node: Node, rest: Sequence[str], filters: Mapping[str, str]) -> Any:
        rest = node.canonical(rest)
        base, workspace = "/api", None
        if rest[:1] == ["workspaces"] and len(rest) > 2 and NAME.fullmatch(rest[1]):
            workspace = rest[1]
            base, rest = f"/api/workspaces/{workspace}", rest[2:]
        match rest:
            case ["runs", run_id] if ID.fullmatch(run_id):
                return node.run(run_id, workspace)
            case ["runs", run_id, "events"] if ID.fullmatch(run_id):
                return node.get(f"{base}/runs/{run_id}/events")
            case ["runs"]:
                return node.list_runs({"name": workspace or node.default(), "default": workspace is None})
            case ["approvals"]:
                return node.get(f"{base}/approvals")
            case ["connections"]:
                return node.get(f"{base}/connections")
            case ["audit"]:
                return node.get(f"{base}/audit")
            case ["workflows"]:
                return node.get(f"{base}/workflows")
            case ["workflows", "plan"]:
                return _of_file(node, f"{base}/workflows/plan", filters)
            case ["panels", "studio", "graph"]:  # to read only: a change needs the page of that server
                return _of_file(node, f"{base}/panels/studio/graph", filters)
            case ["status"]:
                return node.get(f"{base}/status")
            case ["plugins"] if workspace is None:
                return node.get("/api/plugins")
        raise LookupError("no such address")

    def _static(self, path: str) -> None:
        if path.startswith("/login/"):
            return self.server.gate.single_sign_on(self)
        name = {"/": "index.html", "/login": "login.html"}.get(path, path[1:])
        if name.startswith(PLUGINS):
            self._authorize()
            file: File = self.server.assets.read_panel(name.removeprefix(PLUGINS))
        else:
            file = self.server.assets.read(name)
        data, headers = file.coded(self.headers.get("Accept-Encoding"))
        self._send(data, file.type, 200, **headers)

    def _channel(self, action: str) -> None:
        """A call of an outbound node. Its token opens these three addresses, for its own queue only."""
        if self.headers.get("Origin"):
            raise Refuse(403, "a browser cannot use this address")
        scheme, _, value = (self.headers.get("Authorization") or "").partition(" ")
        node = channel.identify(list(self.server.nodes.values()), value.strip(), self.server.token) if scheme.lower() == "bearer" else None
        if node is None or self.server.gate.access and self.server.gate.access.by_token(value.strip()):
            raise Refuse(401, "this is not the token of an outbound node")
        self.server.move(node.slots)
        body = self._body(MAX_REPLY, Redactor([value.strip()]).redact)
        match action:
            case "poll":
                self._json({"commands": node.take(self._gone)})
            case "report":
                node.report(body)
                self._json({"ok": True})
            case "result":
                try:
                    self._json({"ok": node.finish(body.get("id"), body.get("status"), body.get("value"))})
                except ValueError:
                    raise Refuse(400, "status must be an HTTP status") from None
            case _:
                raise LookupError("no such address")

    def _gone(self) -> bool:
        """True if the client closed the connection. Then it cannot get an action."""
        readable, _, _ = select.select([self.connection], [], [], 0)
        try:
            # TLS has no peek. The body is read, thus only the end of the connection can come now.
            flags = 0 if isinstance(self.connection, ssl.SSLSocket) else socket.MSG_PEEK
            return bool(readable) and self.connection.recv(1, flags) == b""
        except OSError:
            return True

    def _post(self) -> None:
        if self.path.startswith("/node/"):
            return self._channel(self.path.removeprefix("/node/"))
        self._origin()
        path = urlsplit(self.path).path
        if path == "/login":
            return self._login()
        if path == "/logout":
            return self.server.gate.sign_out(self)
        name = self._authorize()  # before the body: a client without a token cannot send data
        body = self._body()
        if path == users.SESSIONS or path.startswith(f"{users.SESSIONS}/"):
            return self._sessions(path, body)
        above = body.pop("as", None)
        if above is not None and self._caller.who.name == "admin" and self._caller.session is None:
            # A hub above this one has the token of this hub, and names its user. The name stays the same on each way, thus one person has one vote.
            if not isinstance(above, str) or not re.fullmatch(USER, above):
                raise Refuse(400, "as must be the name of a user")
            name = above
        behalf = {"as": name} if name else {}  # the node records the user
        match path.split("/")[1:]:
            case ["api", "kill-all"]:
                self._kill_all(behalf)
            case ["api", "sql"]:
                self._sql(body.get("statement"))
            case ["api", "nodes", name, *rest]:
                node = self.server.find(name)
                address, values = permitted(node.canonical(rest), body)
                try:
                    status, value = node.call("POST", address, values | behalf, seconds=ACTION_S)
                except NodeError as error:
                    raise NodeError(f"{error}. {LOST if error.sent else 'The node did not get the action'}") from None
                finally:
                    node.wake()
                self._json(value, status)
            case _:
                raise LookupError("no such address")

    def _sql(self, statement: Any) -> None:
        """One SELECT on the local journal. The operator permits it with sql_root."""
        if self.server.sql_root is None:
            raise Refuse(403, "SQL is off. The operator sets sql_root in hub.toml")
        if not isinstance(statement, str) or not statement.strip():
            raise Refuse(400, "statement must be a text")
        rows, size = [], 0
        try:
            for row in sql.select(self.server.sql_root, statement, rows=SQL_ROWS, seconds=SQL_S):
                size += len(json.dumps(row, default=str))
                if size > MAX_REPLY:
                    raise Refuse(400, "the result is too large. Select less")
                rows.append(row)
        except (sqlite3.Error, sqlite3.Warning, ValueError) as error:
            raise Refuse(400, str(error)) from None
        self._json({"rows": rows})

    def _kill_all(self, behalf: dict[str, str]) -> None:
        """Send the action to each node, also to a node that did not answer before. Status 207: not all nodes confirmed."""
        nodes = list(self.server.nodes.values())
        results = []
        for node, answer in zip(nodes, each(nodes, lambda node: node.call("POST", STOP_ALL, behalf, seconds=ACTION_S))):
            if isinstance(answer, NodeError):
                results.append({"node": node.name, "stopped": None if answer.sent else False, "detail": str(answer)})
            else:
                status, value = answer
                if isinstance(node, HubNode) and isinstance(value, dict) and isinstance(value.get("nodes"), list):
                    results += [{"node": f"{node.name}.{row.get('node')}", "stopped": row.get("stopped"), "detail": str(row.get("detail"))} for row in value["nodes"] if isinstance(row, dict)]
                    node.wake()
                    continue
                detail = (value.get("message") or value.get("error")) if isinstance(value, dict) else None
                results.append({"node": node.name, "stopped": status == 200, "detail": str(detail)})
            node.wake()
        done = all(result["stopped"] is True for result in results)
        self._json({"all_stopped": done, "nodes": results}, 200 if done else 207)

    def _login(self) -> None:
        if not self.headers.get("Origin"):
            raise Refuse(403, "an Origin header is necessary")
        self.server.gate.sign_in(self, self._body().get("token"))


def _serve(port: int, host: str | None, secure: ssl.SSLContext | None) -> int:
    config = settings()
    if host:
        config = config.model_copy(update={"host": host})
    nodes = channel.load(config, channel.Queue(directory() / "hub_queue.db") if any(table.mode == "outbound" for table in config.nodes.values()) else None)
    server = Server(port, nodes, token(), config)
    server.tls = secure

    def stop(*_: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    for node in nodes:
        threading.Thread(target=node.follow, daemon=True).start()
    address = f"[{config.host}]" if ":" in config.host else config.host
    print(f"unop-hub: http{'s' if secure else ''}://{address}:{server.port}/login\nunop-hub: the token is in {directory()}/hub.token",
          file=sys.stderr, flush=True)
    # A signal must not interrupt the hand-over of a connection: that can lose it. The main thread only waits.
    work = threading.Thread(target=server.serve_forever, daemon=True)
    try:
        with contextlib.suppress(KeyboardInterrupt):
            work.start()
            while work.is_alive():
                work.join(1)
    finally:
        server.shutdown()
        server.server_close()
        server.gate.close()
        for node in nodes:
            node.close()
    return 0


def _query(config: Config, hub: Node, filters: dict[str, str]) -> Any:
    """Ask the nodes. An outbound node answers only the hub that runs, thus ask that hub if there is one."""
    if all(table.mode == "direct" for table in config.nodes.values()):
        return query.run(channel.load(config), filters)
    hub.peer, hub.me = "the hub", "this command"
    try:
        status, answer = hub.call("GET", f"/api/query?{urlencode(filters)}", seconds=ACTION_S)
    except NodeError as error:
        raise HubError(f"an outbound node answers only a hub that runs, and the hub gives no answer: {error}."
                       " Start unop-hub, or set --port or --hub") from None
    finally:
        hub.close()
    if status != 200:
        raise HubError(answer.get("error", f"status {status}"))
    return answer


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="unop-hub", description="One console for several unop servers. Stop with Ctrl-C.")
    parser.add_argument("--port", type=int, default=7080, help="default: %(default)s")
    parser.add_argument("--host", help="address to listen on. Default: host in hub.toml, or 127.0.0.1")
    tls.add_arguments(parser)
    commands = parser.add_subparsers(dest="command")
    ask = commands.add_parser("query", help="Count runs or step attempts of all nodes. Print JSON.")
    for name in query.FILTERS[:-1]:
        ask.add_argument("--" + name.replace("_", "-"), choices=query.GROUPS if name == "group_by" else None)
    ask.add_argument("--duration", action="store_const", const="1", help="add the duration of the ended runs")
    ask.add_argument("--hub", metavar="URL", help="address of the hub, for example https://127.0.0.1:7080 if it has TLS. Default: http://127.0.0.1 and --port")
    ask.add_argument("--tls-ca", default="", metavar="FILE", help="CA of the hub, if it has a private certificate")
    local = commands.add_parser("sql", help="Run one SELECT on a journal of this computer. Print one JSON object for each row.")
    local.add_argument("statement")
    local.add_argument("--root", type=Path, default=Path(), help="workspace directory. Default: this directory")
    args = parser.parse_args(argv)
    try:
        if args.command == "sql":
            for row in sql.select(args.root, args.statement):
                print(json.dumps(row))
            return 0
        if args.command == "query":
            filters = {name: value for name in query.FILTERS if (value := getattr(args, name)) is not None}
            table = NodeTable(url=args.hub or f"http://127.0.0.1:{args.port}", token_ref=f"file://{directory()}/hub.token",
                              tls_ca=args.tls_ca, tls_cert=str(args.tls_cert or ""), tls_key=str(args.tls_key or ""))
            answer = _query(settings(), Node("hub", table), filters)
            print(json.dumps(answer, indent=2))
            return 0 if answer["complete"] else 1
        return _serve(args.port, args.host, tls.context(args.tls_cert, args.tls_key, args.tls_client_ca))
    except (AssetError, HubError, tls.TlsError, users.UsersError, query.QueryError, sqlite3.Error, OSError, OverflowError) as error:
        print(f"unop-hub: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
