"""HTTP server: API, events, webhooks, and the web page."""

import argparse
import contextlib
import json
import re
import signal
import socket
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from unop import docs, schema
from unop.defaults.secrets import Redactor
from unop_ui import metrics, tls, users
from unop_ui.assets import PLUGINS, AssetError, Assets, File, Panel

from . import config, guard, openapi
from .hooks import Declared, NotAccepted, Refuse, Webhooks
from .measure import Measure
from .workspace import ACTOR, Busy, Rejected, Workspace, Workspaces, choose, named

UI = Path(__file__).parent / "ui"
MAX_BODY = 1024 * 1024
MAX_CONNECTIONS = 64
MAX_STREAMS = 16
HEARTBEAT_S = 15.0
POLL_S = 0.3
HEADERS = {
    "Content-Security-Policy": "default-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin", "Cache-Control": "no-store"}


def _number(text: str) -> int:
    if not re.fullmatch(r"\d{1,18}", text, re.A):
        raise Refuse(400, "a number is necessary")
    return int(text)


def answer(workspace: Workspace, method: str, path: str, query: Mapping[str, str], body: Mapping[str, Any]) -> tuple[int, Any]:
    """Do one API request, without HTTP. The caller checked the identity of the client. See failure() for the errors."""
    match method, *path.split("/")[1:]:
        case "GET", "api", "workflows":
            return 200, workspace.workflows()
        case "POST", "api", "workflows":
            return 201, workspace.create(body.get("name"), body.get("template"))
        case "GET", "api", "workflows", "plan":
            return 200, workspace.plan(query.get("path"))
        case "GET", "api", "runs":
            return 200, workspace.runs(min(max(_number(query.get("limit", "50")), 1), 500))
        case "GET", "api", "runs", run_id:
            return 200, workspace.run(run_id)
        case "GET", "api", "runs", run_id, "events":
            return 200, workspace.run_events(run_id)
        case "GET", "api", "approvals":
            return 200, workspace.approvals()
        case "GET", "api", "connections":
            return 200, workspace.connections()
        case "GET", "api", "plugins":
            return 200, guard.view(workspace, query["path"]) if "path" in query else guard.packages()
        case "POST", "api", "plugins", "toggle":
            return 200, guard.toggle(workspace, body)
        case "GET", "api", "audit":
            return 200, workspace.audit(min(max(_number(query.get("limit", "100")), 1), 500))
        case "GET", "api", "status":
            return 200, {"halted": workspace.halted()}
        case "POST", "api", "runs":
            values = body.get("vars") or {}
            if not isinstance(values, dict):
                raise Refuse(400, "vars must be a JSON object")
            dry, fixtures = body.get("dry_run", False), body.get("fixtures")
            if not isinstance(dry, bool):  # a wrong value must not start a live run
                raise Refuse(400, "dry_run must be true or false")
            if fixtures is not None and not (dry and isinstance(fixtures, dict)):
                raise Refuse(400, "fixtures must be a JSON object, and needs dry_run")
            if dry:
                return 200, workspace.dry_run(body.get("path"), values, fixtures or {})
            return 202, workspace.start(body.get("path"), values)
        case "POST", "api", "runs", run_id, "fork":
            step = body.get("from")
            if not isinstance(step, str) or not re.fullmatch(r"[a-z][a-z0-9_/-]*", step, re.A):
                raise Refuse(400, "from must be a step ID")
            return 202, workspace.fork(run_id, step)
        case "POST", "api", "runs", run_id, ("resume" | "rollback") as command:
            return 202, workspace.proceed(command, run_id)
        case "POST", "api", "runs", run_id, "settle":
            if not isinstance(body.get("calls"), dict):
                raise Refuse(400, "calls must be a JSON object")
            return 202, workspace.settle(run_id, body["calls"])
        case "POST", "api", "runs", run_id, "replay":
            return 200, workspace.replay(run_id)
        case "POST", "api", "runs", run_id, "kill":
            return 202, workspace.kill(run_id)
        case "POST", "api", "runs", run_id, "pause":
            workspace.run(run_id)  # only an ID from the journal becomes an argument
            return 202, {"run_id": run_id} | workspace.act("pause", run_id)
        case "POST", "api", "runs", run_id, "steer":
            if not isinstance(body.get("message"), str):
                raise Refuse(400, "message must be a text")
            workspace.run(run_id)
            workspace.act("steer", run_id, "-", stdin=body["message"])
            return 202, {"run_id": run_id}
        case "POST", "api", "kill-all":
            return 200, workspace.kill_all()
        case "POST", "api", "rearm":
            return 200, workspace.act("rearm")
        case "POST", "api", "approvals", approval_id:
            if not isinstance(body.get("grant"), bool):
                raise Refuse(400, "grant must be true or false")
            return 202, workspace.decide(approval_id, body["grant"])
    raise LookupError("no such address")


def reference(kind: str, name: str | None) -> Any:
    """What 'unop docs', 'unop schema', and 'unop skills' print. It is the same for each workspace."""
    found: dict[Any, Any] = {**(docs.topics() if kind == "docs" else schema.MODELS if kind == "schema" else docs.skills())}
    if name is None:
        return list(found)
    if name not in found:
        raise LookupError(f"no such name. Available: {', '.join(found)}")
    if kind == "schema":
        return found[name].model_json_schema()
    return {"name": name, "text": found[name] if kind == "docs" else found[name].read_text(encoding="utf-8")}


def route(spaces: Workspaces, method: str, path: str, query: Mapping[str, str], body: Mapping[str, Any]) -> tuple[int, Any]:
    """answer() for the workspace in the address."""
    if (method, path) == ("GET", "/api/workspaces"):
        return 200, spaces.describe()
    if (method, path) == ("POST", "/api/workspaces/kill-all"):  # /api/kill-all is for one workspace only
        done, results = spaces.kill_all()
        return 200 if done else 207, {"message": "; ".join(f"{item['workspace']}: {item['detail']}" for item in results), "workspaces": results}
    match method, *path.split("/")[1:]:
        case "GET", "api", ("docs" | "schema" | "skills") as kind:
            return 200, reference(kind, None)
        case "GET", "api", ("docs" | "schema" | "skills") as kind, name:
            return 200, reference(kind, name)
        case "GET", "api", "templates":
            return 200, [{"name": name, "summary": docs.summary(folder)} for name, folder in docs.templates().items()]
    workspace, rest = spaces.split(path)
    return answer(workspace, method, rest, query, body)


def failure(error: Exception) -> tuple[int, str]:
    """The status and the message for an error of answer()."""
    match error:
        case Refuse() | users.Denied():
            return error.status, str(error)
        case LookupError():
            return 404, str(error.args[0])
        case Rejected():
            return 409, str(error)
        case Busy():
            return 429, "too many active commands"
        case PermissionError():
            return 403, str(error)
    raise error


class Server(tls.TlsServer, ThreadingHTTPServer):
    daemon_threads = True
    server_bind = TCPServer.server_bind  # HTTPServer also looks up the name of the computer: without reverse DNS, that can take 35 s
    hooks = True  # False: this program has no webhooks
    prog = "unop-daemon"
    first: str | None = None  # the panel that shows first

    def __init__(self, address: tuple[str, int], workspaces: Workspaces, token: str, settings: config.Config) -> None:
        self.address_family = socket.AF_INET6 if ":" in address[0] else socket.AF_INET
        super().__init__(address, Handler)
        self.workspaces = workspaces
        self.port = int(self.server_address[1])
        self.token = token
        self.gate = users.Gate(token, settings.users, "unop-daemon/cookie/v1", settings.access, path=config.directory() / "daemon_sessions.db", longest=settings.session_max_s, metrics_ref=settings.metrics_token_ref)
        self.gate.name = self.cookie = f"unop_{self.port}"  # a browser sends cookies to each port of a host
        self.hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}", f"[{address[0]}]:{self.port}" if ":" in address[0] else f"{address[0]}:{self.port}", *settings.allowed_hosts}
        tables = {name: dict(table.webhooks) for name, table in settings.workspaces.items()}
        tables[workspaces.default] = settings.webhooks | tables.get(workspaces.default, {})
        self.webhooks = {name: Webhooks(tables.get(name, {}), item.root / ".runtime/webhooks.json", self.hide) for name, item in workspaces.all.items()}
        self.declared = Declared(workspaces, {name: {hook.secret_ref for hook in table.values()} for name, table in tables.items()})
        self._hidden = self.gate.secrets()
        self.redactor = Redactor(self._hidden)  # the journal has only redacted texts
        self.warnings = [text for hooks in self.webhooks.values() for text in hooks.known()]
        self.assets = Assets(UI, ui_dir=settings.ui_dir, base=config.directory(), **dict(settings.ui))
        self.measure = Measure(workspaces)
        self.stopped = threading.Event()
        self.streams = threading.BoundedSemaphore(MAX_STREAMS)
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def hide(self, secret: str) -> None:
        """No answer contains this value from now on."""
        if secret not in self._hidden:
            self._hidden = self._hidden | {secret}
            self.redactor = Redactor(self._hidden)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        error = sys.exception()
        if not isinstance(error, OSError):  # the client closed the connection
            print(f"unop-daemon: {type(error).__name__}", file=sys.stderr)


class Handler(BaseHTTPRequestHandler):
    """One request for each connection (HTTP/1.0)."""

    server: Server
    timeout = 10
    server_version = "unop-daemon"
    sys_version = ""
    _caller: users.Caller

    def do_GET(self) -> None:
        self._handle(self._get)

    def do_POST(self) -> None:
        self._handle(self._post)

    def do_DELETE(self) -> None:
        self._handle(self._delete)

    def _handle(self, route: Any) -> None:
        try:
            if self.headers.get("Host") not in self.server.hosts:
                raise Refuse(421, "the Host header is not permitted")
            route()
        except (Refuse, users.Denied, LookupError, Rejected, Busy, PermissionError) as error:
            status, message = failure(error)
            self._json({"error": message}, status)

    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        self.log_message('"%s %s" %s', self.command, urlsplit(self.path).path, str(int(code)))  # a query can have a code of a sign-in

    # Replies.

    def _send(self, body: bytes, type_: str, status: int = 200, **headers: str) -> None:
        self.send_response(status)
        for name, value in {**HEADERS, "Content-Type": type_, "Content-Length": str(len(body)),
                            **{key.replace("_", "-"): value for key, value in headers.items()}}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, value: Any, status: int = 200, **headers: str) -> None:
        self._send(json.dumps(self.server.redactor.clean(value), ensure_ascii=False).encode(), "application/json", status, **headers)

    # Checks.

    def _authorize(self) -> None:
        """The access plugin knows the users. This server knows only their names."""
        ACTOR.set(None)
        self._caller = self.server.gate.identify(self)
        if who := self.server.gate.user(self._caller):
            ACTOR.set(who.name)

    def _sessions(self, path: str, body: Mapping[str, Any]) -> None:
        status, value = self.server.gate.answer(self._caller, self.command, path, body)
        self._json(value, status)

    def _origin(self) -> None:
        origin = self.headers.get("Origin")
        if origin is not None and origin not in (f"http://{self.headers['Host']}", f"https://{self.headers['Host']}"):
            raise Refuse(403, "the Origin header is not permitted")

    def _body(self) -> bytes:
        length = self.headers.get("Content-Length") or "0"
        if self.headers.get("Transfer-Encoding") or not re.fullmatch(r"\d{1,12}", length, re.A):
            raise Refuse(411, "Content-Length is necessary")
        if int(length) > MAX_BODY:
            raise Refuse(413, f"the maximum body is {MAX_BODY} bytes")
        body = self.rfile.read(int(length))
        if len(body) != int(length):
            raise Refuse(400, "the body is not complete")
        return body

    @staticmethod
    def _object(body: bytes) -> dict[str, Any]:
        try:
            value = json.loads(body or b"{}")
            json.dumps(value, ensure_ascii=False).encode()  # half of a surrogate pair is no text: no file and no program can get it
        except (ValueError, RecursionError):
            value = None
        if not isinstance(value, dict):
            raise Refuse(400, "the body must be a JSON object")
        return value

    # Routes.

    def _get(self) -> None:
        url = urlsplit(self.path)
        if url.path == "/metrics":
            if not self.server.gate.scrapes(self):
                self._authorize()
            return self._send(self.server.redactor.redact(metrics.render(self.server.measure.families(self.server.gate.laptops()))).encode(), metrics.TYPE)
        if not url.path.startswith("/api/"):
            return self._static(url.path)
        self._authorize()
        if url.path == "/api/ui":
            known = self.server.gate.page(self._caller, self, self.server.assets.describe())
            return self._json(known | ({"first": self.server.first} if self.server.first else {}))
        if url.path == "/api/openapi.json":
            return self._json(openapi.build(self.server.cookie, self.server.prog, self.server.hooks))
        if url.path == users.SESSIONS:
            return self._sessions(url.path, {})
        query = {key: values[-1] for key, values in parse_qs(url.query).items()}
        workspace, path = self.server.workspaces.split(url.path)
        if path == "/api/events":
            after = self.headers.get("Last-Event-ID") or query.get("after")
            return self._stream(workspace, workspace.last_event() if after is None else _number(after))
        if path.startswith("/api/panels/"):
            return self._json(self.server.assets.call("GET", path.removeprefix("/api/panels/"), workspace, query, {}))
        status, value = route(self.server.workspaces, "GET", url.path, query, {})
        self._json(value, status)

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

    def _stream(self, workspace: Workspace, seq: int) -> None:
        if not self.server.streams.acquire(blocking=False):
            raise Refuse(503, "too many event streams")
        try:
            halted = workspace.halted()
            self.send_response(200)
            for name, value in {**HEADERS, "Content-Type": "text/event-stream"}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(b": connected\n\n")
            quiet = time.monotonic()
            while not self.server.stopped.wait(POLL_S) and not self.server.gate.ended(self._caller, self):
                if halted != (halted := workspace.halted()):  # 'kill --all' and 'rearm' can have no journal event
                    self.wfile.write(f"event: status\ndata: {json.dumps({'halted': halted})}\n\n".encode())
                events = workspace.events(seq)
                for event in events:
                    seq = event["seq"]
                    self.wfile.write(f"id: {seq}\nevent: journal\ndata: {json.dumps(self.server.redactor.clean(event))}\n\n".encode())
                if events:
                    quiet = time.monotonic()
                elif time.monotonic() - quiet > HEARTBEAT_S:
                    self.wfile.write(b": heartbeat\n\n")
                    quiet = time.monotonic()
        finally:
            self.server.streams.release()

    def _post(self) -> None:
        self._origin()
        path = urlsplit(self.path).path
        if path == "/login":
            return self._login()
        if path == "/logout":
            return self.server.gate.sign_out(self)
        if path.startswith("/hooks/") and self.server.hooks:
            return self._webhook(path.removeprefix("/hooks/"))
        self._authorize()  # before the body: a client without a token cannot send data
        body = self._object(self._body())
        if path == users.SESSIONS or path.startswith(f"{users.SESSIONS}/"):
            return self._sessions(path, body)
        if (behalf := body.get("as")) is not None:  # a hub names its user. The name of the hub stays in front of it
            if "admin" not in self._caller.who.roles:  # else one approver gives the votes of two persons
                raise Refuse(403, "only the admin can send as. A hub has the token of this server")
            if not isinstance(behalf, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._@+|:='-]{0,255}", behalf):
                raise Refuse(400, "as must be the name of a user")
            ACTOR.set(f"{ACTOR.get() or 'hub'}/{behalf}")
        workspace, rest = self.server.workspaces.split(path)
        if rest.startswith("/api/panels/"):
            return self._json(self.server.assets.call("POST", rest.removeprefix("/api/panels/"), workspace, {}, body))
        status, value = route(self.server.workspaces, "POST", path, {}, body)
        self._json(value, status)

    def _delete(self) -> None:
        self._origin()
        self._authorize()
        self._sessions(urlsplit(self.path).path, {})

    def _login(self) -> None:
        if not self.headers.get("Origin"):
            raise Refuse(403, "an Origin header is necessary")
        self.server.gate.sign_in(self, self._object(self._body()).get("token"))

    def _webhook(self, name: str) -> None:
        """/hooks/<name> is of the default workspace, and /hooks/<workspace>/<name> is of a named one. daemon.toml wins over a workflow file."""
        space, _, name = name.rpartition("/")
        space = space or self.server.workspaces.default
        workspace, hooks = self.server.workspaces[space], self.server.webhooks[space]
        body = self._body()
        signature = self.headers.get("X-Unop-Signature") or ""
        try:
            hook = hooks.hooks.get(name) or self.server.declared.find(space, name)
        except NotAccepted:
            return self._json({"run_id": None, "state": "NOT_ACCEPTED"}, 409)
        path = hooks.verify(hook, self.headers.get("X-Unop-Timestamp") or "", signature, body)
        try:
            result = workspace.start(path, {"event": self._object(body)})
        except (Busy, LookupError):
            hooks.forget(signature)
            raise
        if result["state"] in ("NOT_ACCEPTED", "REFUSED"):  # no run started and nothing keeps the event: the sender must try again
            hooks.forget(signature)
            return self._json({key: result[key] for key in ("run_id", "state")}, 409 if result["state"] == "NOT_ACCEPTED" else 503)
        self._json({key: result[key] for key in ("run_id", "state")}, 202)


def _check_webhooks(workspaces: Workspaces, settings: config.Config) -> None:
    owner: dict[str, str] = {}
    for space, hooks in [(workspaces.default, settings.webhooks), *((name, table.webhooks) for name, table in settings.workspaces.items())]:
        for name, hook in hooks.items():
            if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
                raise config.ConfigError(f"webhook {name!r}: use letters, digits, - and _")
            if owner.setdefault(hook.secret_ref, space) != space:  # a delivery to one could be sent again to the other
                raise config.ConfigError(f"webhook {name}: the workspaces {owner[hook.secret_ref]} and {space} must not use the same secret_ref")
            try:
                workspaces[space].workflow(hook.path)
            except LookupError:
                raise config.ConfigError(f"webhook {name}: {hook.path} is not a workflow below {workspaces[space].root}") from None


def main(argv: Sequence[str] | None = None, *, prog: str = "unop-daemon", port: int = 7070, panels: Mapping[str, Panel] | None = None) -> int:
    """panels: a program such as unop-studio adds them. The first one shows first, and that program has no webhooks."""
    parser = argparse.ArgumentParser(prog=prog, description="Serve unop workspaces. Stop with Ctrl-C.")
    parser.add_argument("--root", type=Path, help="directory of the default workspace. Default: this directory, if no workspace has a name")
    parser.add_argument("--workspace", action="append", default=[], metavar="NAME=PATH", help="add a named workspace. You can repeat this option")
    parser.add_argument("--port", type=int, default=port, help="default: %(default)s")
    tls.add_arguments(parser)
    args = parser.parse_args(argv)
    if args.root and not args.root.is_dir():
        parser.error(f"{args.root} is not a directory")
    try:
        settings = config.load()
        if panels:
            settings = settings.model_copy(update={"webhooks": {}, "ui": settings.ui.model_copy(update={"panels": {**panels, **settings.ui.panels}})})
        tables = {name: config.directory() / Path(table.path).expanduser() for name, table in settings.workspaces.items()}
        try:
            workspaces = choose(args.root, tables | named(args.workspace))
        except ValueError as error:
            raise config.ConfigError(str(error)) from None
        _check_webhooks(workspaces, settings)
        secure = tls.context(args.tls_cert, args.tls_key, args.tls_client_ca)
        server = Server((settings.host, args.port), workspaces, config.token(), settings)
        server.tls = secure
        server.prog = prog
        server.hooks, server.first = not panels, next(iter(panels), None) if panels else None
    except (AssetError, config.ConfigError, tls.TlsError, users.UsersError, OSError, OverflowError) as error:
        print(f"{prog}: {error}", file=sys.stderr)
        return 1

    def stop(*_: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    host = f"[{settings.host}]" if ":" in settings.host else settings.host
    print(f"{prog}: http{'s' if secure else ''}://{host}:{server.port}/login\n{prog}: the token is in {config.directory()}/daemon.token",
          *(f"\n{prog}: warning: {text}" for text in server.warnings), sep="", file=sys.stderr, flush=True)
    # A signal must not interrupt the hand-over of a connection: that can lose it. The main thread only waits.
    work = threading.Thread(target=server.serve_forever, daemon=True)
    try:
        with contextlib.suppress(KeyboardInterrupt):
            work.start()
            while work.is_alive():
                work.join(1)
    finally:
        for number in (signal.SIGINT, signal.SIGTERM):  # a second signal must not leave a child without a parent
            signal.signal(number, signal.SIG_IGN)
        server.stopped.set()
        server.shutdown()
        server.server_close()
        server.gate.close()
        workspaces.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
