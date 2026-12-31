"""A scripted MCP server for the tests of the events. It writes JSON-RPC by hand, so it can also break the protocol.

PLAN is a JSON file: {"era": "modern" | "legacy", "starts": [[item, ...], ...], ...}. Each start of the server, or each stream, takes
the next list. An item is a message, a raw line, or "EXIT". LOG gets each message of the client, and "start PID".
"""

import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SUBSCRIPTION = "io.modelcontextprotocol/subscriptionId"


def note(method: str, **params: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "method": method, "params": params}


class Peer:
    def __init__(self, plan: dict[str, Any], log: Path) -> None:
        self.plan, self.log = plan, log
        self.modern = plan.get("era", "modern") == "modern"

    def write(self, value: Any) -> None:
        with self.log.open("a") as file:
            file.write(json.dumps(value) + "\n")

    def script(self) -> list[Any]:
        """The next list. After the last one, the server is quiet."""
        used = sum(line == '"script"' for line in self.log.read_text().splitlines())
        self.write("script")
        return self.plan["starts"][used] if used < len(self.plan["starts"]) else []

    def answer(self, message: dict[str, Any]) -> tuple[list[Any], bool]:
        """The messages, and True if the stream of the events comes after them."""
        self.write(message)
        method, key, params = message.get("method"), message.get("id"), message.get("params") or {}
        capabilities = {"tools": {}, "resources": {"subscribe": True}, "extensions": self.plan.get("extensions", {})}

        def result(**values: Any) -> dict[str, Any]:
            return {"jsonrpc": "2.0", "id": key, "result": {"resultType": "complete", **values} if self.modern else values}

        cache = {"ttlMs": 0, "cacheScope": "private"} if self.modern else {}
        if method == "server/discover" and self.modern:
            return [result(supportedVersions=["2026-07-28"], capabilities=capabilities, **cache)], False
        if method == "initialize" and not self.modern:
            return [result(protocolVersion="2025-11-25", capabilities=capabilities, serverInfo={"name": "mock", "version": "1"})], False
        if method == "subscriptions/listen" and self.modern:
            honored = self.plan.get("honored", params["notifications"])
            return [note("notifications/subscriptions/acknowledged", notifications=honored, _meta={SUBSCRIPTION: key})], True
        if method == "events/stream" and params["name"] == "build.finished":
            return [note("notifications/events/active", cursor=None, truncated=False, heartbeatMs=15000, _meta={SUBSCRIPTION: key})], True
        if method == "resources/subscribe" and not self.modern:
            return [result()], params["uri"] == self.plan.get("last")
        if method == "ping" and not self.modern:
            return [result()], False
        if method == "tools/list":
            return [result(tools=[{"name": "record", "inputSchema": {"type": "object"}}], **cache)], False
        if method == "tools/call":
            failed = bool(self.plan.get("fail"))
            return [result(content=[{"type": "text", "text": f"text with {os.environ.get('TOKEN')}"}], isError=failed)], False
        return ([] if key is None else [{"jsonrpc": "2.0", "id": key, "error": {"code": -32601, "message": f"no {method}"}}]), False

    def stamp(self, item: Any, key: Any) -> str:
        if isinstance(item, dict) and self.modern:
            item = item | {"params": item.get("params", {}) | {"_meta": {SUBSCRIPTION: key}}}
        return item if isinstance(item, str) else json.dumps(item)


def stdio(peer: Peer) -> None:
    peer.write(f"start {os.getpid()}")
    print("stderr has", os.environ.get("TOKEN"), file=sys.stderr)
    for line in sys.stdin:
        message = json.loads(line)
        if message.get("method") == peer.plan.get("die"):
            os._exit(1)
        lines, stream = peer.answer(message)
        for item in lines:
            print(json.dumps(item), flush=True)
        for item in peer.script() if stream else ():
            if item == "EXIT":
                time.sleep(0.2)  # the client reads what came before
                os._exit(1)
            print(peer.stamp(item, message.get("id")), flush=True)


def http(peer: Peer) -> ThreadingHTTPServer:
    """Streamable HTTP. The path /moved redirects to another origin."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None: ...

        def head(self, status: int, kind: str | None = None, **headers: str) -> None:
            self.close_connection = True
            self.send_response(status)
            for name, value in ({"Content-Type": kind} if kind else {}).items() | headers.items():
                self.send_header(name.replace("_", "-"), value)
            self.end_headers()

        def event(self, text: str) -> None:
            self.wfile.write(f"data: {text}\n\n".encode())
            self.wfile.flush()

        def play(self, key: Any) -> None:
            for item in peer.script():
                if item == "EXIT":
                    return
                self.event(peer.stamp(item, key))
            while not peer.plan.get("stop"):  # keep the stream open
                time.sleep(0.05)
                self.wfile.write(b":\n\n")

        def do_GET(self) -> None:
            peer.write({"get": self.headers.get("Mcp-Session-Id"), "auth": self.headers.get("Authorization")})
            if peer.plan.get("no_get"):
                return self.head(405)
            self.head(200, "text/event-stream")
            try:
                self.play(None)
            except OSError:
                pass

        def do_DELETE(self) -> None:
            self.head(200)

        def do_POST(self) -> None:
            message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/moved":
                peer.write({"moved": True})
                return self.head(307, Location=peer.plan["elsewhere"])
            peer.write({"name": self.headers.get("Mcp-Name"), "auth": self.headers.get("Authorization")})
            lines, stream = peer.answer(message)
            if not lines:
                return self.head(202)
            if stream and peer.modern:
                self.head(200, "text/event-stream")
                try:
                    self.event(json.dumps(lines[0]))
                    self.play(message["id"])
                except OSError:
                    pass
                return
            self.head(200, "application/json", **({"Mcp_Session_Id": "s1"} if message["method"] == "initialize" else {}))
            self.wfile.write(json.dumps(lines[0]).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    return server


if __name__ == "__main__":
    stdio(Peer(json.loads(Path(os.environ["PLAN"]).read_text()), Path(os.environ["LOG"])))
