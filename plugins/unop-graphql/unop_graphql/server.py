"""The program unop-graphql: one query in a terminal, or an HTTP endpoint on this computer."""

import argparse
import contextlib
import hmac
import json
import os
import secrets
import signal
import socket
import sys
import threading
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from typing import Any

from .engine import SCHEMA, run

MAX_BODY = 100_000
MAX_CONNECTIONS = 16


class TokenError(Exception):
    pass


def token(directory: Path) -> str:
    """Return the token of this program. Create it at the first start."""
    path = directory / "graphql.token"
    directory.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        if path.stat().st_mode & 0o077:
            raise TokenError(f"other users can read {path}. Use chmod 600, or delete it to get a new token") from None
        value = path.read_text(encoding="utf-8").strip()
        if len(value) < 32:
            raise TokenError(f"{path} has no valid token. Delete it to get a new token") from None
        return value
    value = secrets.token_urlsafe(32)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(value + "\n")
    return value


class Server(ThreadingHTTPServer):
    daemon_threads = True
    server_bind = TCPServer.server_bind  # HTTPServer also looks up the name of the computer: without reverse DNS, that can take 35 s

    def __init__(self, port: int, root: Path, token_: str, host: str = "127.0.0.1", allowed_hosts: Sequence[str] = ()) -> None:
        self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        super().__init__((host, port), Handler)
        self.port, self.root, self.token = int(self.server_address[1]), root, token_
        self.hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}", f"{host}:{self.port}", *allowed_hosts}
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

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
            print(f"unop-graphql: {type(error).__name__}", file=sys.stderr)


class Handler(BaseHTTPRequestHandler):
    """POST /graphql with a bearer token. There is no cookie, thus a web page of a different origin has no access."""

    server: Server
    timeout = 10
    server_version = "unop-graphql"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None: ...

    def do_GET(self) -> None:
        self._handle()

    def do_POST(self) -> None:
        self._handle()

    def _handle(self) -> None:
        status, answer = self._answer()
        body = json.dumps(answer).encode()
        self.send_response(status)
        for name, value in {"Content-Type": "application/json", "Content-Length": str(len(body)), "Cache-Control": "no-store",
                            "X-Content-Type-Options": "nosniff"}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _answer(self) -> tuple[int, dict[str, Any]]:
        def refuse(status: int, message: str) -> tuple[int, dict[str, Any]]:
            return status, {"errors": [{"message": message}]}

        if self.headers.get("Host") not in self.server.hosts:
            return refuse(421, "the Host header is not permitted")
        if (origin := self.headers.get("Origin")) and origin not in {f"{scheme}://{host}" for host in self.server.hosts for scheme in ("http", "https")}:
            return refuse(403, "the Origin header is not permitted")
        scheme, _, value = (self.headers.get("Authorization") or "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(value.strip().encode(), self.server.token.encode()):
            return refuse(401, "send the bearer token")
        if self.path != "/graphql":
            return refuse(404, "no such address. Use /graphql")
        if self.command != "POST":
            return refuse(405, "use POST")
        length = self.headers.get("Content-Length") or ""
        if not (length.isascii() and length.isdigit()) or len(length) > 9 or int(length) > MAX_BODY:
            return refuse(413, f"a Content-Length of at most {MAX_BODY} is necessary")
        try:
            body = json.loads(self.rfile.read(int(length)))
        except (ValueError, RecursionError):
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("query"), str) or not isinstance(
                body.get("variables") or {}, dict) or not isinstance(body.get("operationName") or "", str):
            return refuse(400, 'send a JSON object: {"query": "...", "variables": {}, "operationName": null}')
        answer = run(self.server.root, body["query"], body.get("variables"), body.get("operationName"), [self.server.token])
        return 200 if "data" in answer else 400, answer


def serve(root: Path, port: int, host: str, allowed_hosts: Sequence[str]) -> int:
    directory = Path.home() / ".config/unop"
    server = Server(port, root, token(directory), host, allowed_hosts)

    def stop(*_: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    address = f"[{host}]" if ":" in host else host
    print(f"unop-graphql: http://{address}:{server.port}/graphql\nunop-graphql: the token is in {directory}/graphql.token",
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
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="unop-graphql", description="Read-only GraphQL queries on the journal of one workspace."
                                     " Without --query, listen on --host. Stop with Ctrl-C.")
    parser.add_argument("--root", type=Path, default=Path(), help="workspace directory. Default: this directory")
    parser.add_argument("--port", type=int, default=7090, help="default: %(default)s")
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on. Default: 127.0.0.1")
    parser.add_argument("--allowed-host", action="append", default=[], metavar="NAME",
                        help="a further Host header, for example the name of your TLS proxy. You can repeat this option")
    parser.add_argument("--query", help="run one query, print JSON, and stop. '-' reads the query from standard input")
    parser.add_argument("--variables", default="{}", help="JSON object with the variables of --query")
    parser.add_argument("--schema", action="store_true", help="print the schema")
    args = parser.parse_args(argv)
    if args.schema:
        print(SCHEMA, end="")
        return 0
    if args.query is not None:
        try:
            variables = json.loads(args.variables)
        except ValueError:
            variables = None
        if not isinstance(variables, dict):
            parser.error("--variables must be a JSON object")
        answer = run(args.root, sys.stdin.read() if args.query == "-" else args.query, variables)
        print(json.dumps(answer, indent=2))
        return 1 if "errors" in answer else 0
    try:
        return serve(args.root, args.port, args.host, args.allowed_host)
    except (TokenError, OSError, OverflowError) as error:
        print(f"unop-graphql: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
