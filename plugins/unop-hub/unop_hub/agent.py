"""unop-hub-node: connect one server to a hub with calls to the hub only. It opens no listening port.

The hub is not trusted: this program does only the requests of allowed(), and unop on this server keeps all authority.
"""

import argparse
import contextlib
import json
import random
import re
import signal
import sys
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, NamedTuple, Protocol
from urllib.parse import parse_qsl, urlsplit

from unop import plugins

from .channel import HOLD_S
from .nodes import ACTION_S, MAX_REPLY, HubError, Node, NodeError, NodeTable, directory, survey
from .server import USER, permitted

REPORT_S = 3.0
FULL_REPORT_S = 15.0  # maximum time between two reports without a change
MAX_WAIT_S = 30.0
MAX_EVENTS = 20_000
READS = re.compile(r"/api/(?:workspaces|plugins|(?:workspaces/[a-z0-9][a-z0-9_-]{0,63}/)?(?:runs\?limit=\d{1,4}|runs/[A-Za-z0-9-]{1,80}(?:/events)?|approvals|connections|audit|status|workflows|(?:workflows/plan|panels/studio/graph)\?path=[\w.~%+/-]{1,2048}|events\?after=\d{1,18}))", re.A)


class Local(Protocol):
    def call(self, method: str, path: str, body: Any) -> tuple[int, Any]: ...
    def events(self, after: int, base: str) -> tuple[Sequence[Any], bool]: ...
    def close(self) -> None: ...


class Hub(Node):
    peer, me = "the hub", "this node"


class Daemon(Node):
    peer, me = "unop-daemon", "this node"


class DaemonLocal:
    """The API of the unop-daemon on this server."""

    def __init__(self, url: str, token_ref: str) -> None:
        self._node = Daemon("daemon", NodeTable(url=url, token_ref=token_ref))

    def call(self, method: str, path: str, body: Any) -> tuple[int, Any]:
        return self._node.call(method, path, body, seconds=ACTION_S)

    def events(self, after: int, base: str) -> tuple[Sequence[Any], bool]:
        return self._node.events(after, 15.0, base)

    def close(self) -> None: ...


class WorkspaceLocal:
    """Workspace directories, without a daemon and thus without a port."""

    def __init__(self, root: Path | None, named: Sequence[str] = ()) -> None:
        try:
            from unop_daemon import server
            from unop_daemon import workspace
        except ImportError:
            raise HubError("--root and --workspace need the package unop-daemon. Its server does not start") from None
        self._server, self._actor = server, workspace.ACTOR
        try:
            self._workspaces = workspace.choose(root, workspace.named(named))
        except ValueError as error:
            raise HubError(str(error)) from None

    def call(self, method: str, path: str, body: Any) -> tuple[int, Any]:
        url = urlsplit(path)
        name = (body or {}).get("as")
        self._actor.set(f"hub/{name}" if name else None)
        try:
            workspace, rest = self._workspaces.split(url.path)
            if rest == "/api/panels/studio/graph":
                if "ui:studio" not in plugins.discover():
                    raise LookupError("this node does not have the package unop-studio")
                return 200, plugins.load("ui:studio").api(workspace, "GET", "graph", dict(parse_qsl(url.query)), {})
            return self._server.route(self._workspaces, method, url.path, dict(parse_qsl(url.query)), body or {})
        except Exception as error:
            status, message = self._server.failure(error)
            return status, {"error": message}

    def events(self, after: int, base: str) -> tuple[Sequence[Any], bool]:
        workspace, _ = self._workspaces.split(base + "/events")
        found: list[Any] = []
        while len(found) < MAX_EVENTS:
            rows = workspace.events(after)
            if not rows:
                return found, True
            found += [(row["seq"], row["run_id"], row["type"], row["at"]) for row in rows]
            after = rows[-1]["seq"]
        return found, False

    def close(self) -> None:
        self._workspaces.close()


class Command(NamedTuple):
    id: str
    method: str
    path: str
    body: Any
    deadline: float


def allowed(method: str, path: str, body: Any) -> Any:
    """Return the body with the known keys. Raise LookupError for a request that a hub never needs."""
    if method == "GET" and READS.fullmatch(path):
        return None
    if method == "POST" and path.startswith("/api/") and isinstance(body, dict):
        address, values = permitted(path.removeprefix("/api/").split("/"), body)
        if address == path:
            name = body.get("as")  # the user of the hub, for the journal only. It gives no right
            return values | ({"as": name} if isinstance(name, str) and re.fullmatch(USER, name) else {})
    raise LookupError("this node does not permit the request")


class Agent:
    def __init__(self, hub: Node, local: Local) -> None:
        self._hub, self._local = hub, local
        self.stopped = threading.Event()
        self._news = threading.Event()  # an action is complete: send a report now
        self._work = ThreadPoolExecutor(8, "action")
        self._control = ThreadPoolExecutor(1, "control")  # kill-all does not wait for others, and rearm comes after it
        self._said: dict[str, str] = {}

    def _say(self, subject: str, text: str) -> None:
        if text != self._said.get(subject):
            print(f"unop-hub-node: {text}", file=sys.stderr, flush=True)
            self._said[subject] = text

    def _send(self, action: str, value: Any, seconds: float = ACTION_S) -> Any:
        status, answer = self._hub.call("POST", f"/node/{action}", value, seconds=seconds)
        if status != 200 or not isinstance(answer, dict):
            raise NodeError(f"the hub answered with status {status}")
        return answer

    def run(self) -> None:
        reporter = threading.Thread(target=self._report, daemon=True)
        reporter.start()
        wait = 1.0
        while not self.stopped.is_set():
            begin = time.monotonic()
            try:
                commands = self._send("poll", {}, HOLD_S + 10)["commands"]
                now = time.monotonic()
                for item in commands:
                    self._accept(Command(str(item["id"]), item["method"], item["path"], item["body"], now + float(item["ttl_s"])))
                self._say("hub", "connected")
                wait = 1.0
                if not commands and now - begin < 1:  # a different program uses the token of this node
                    self.stopped.wait(1.0)
            except (NodeError, KeyError, TypeError, ValueError) as error:
                self._say("hub", f"no contact with the hub: {error if isinstance(error, NodeError) else 'its answer has a wrong form'}")
                self.stopped.wait(wait * random.uniform(0.5, 1.0))  # many nodes must not come back at the same time
                wait = min(wait * 2, MAX_WAIT_S)

    def _accept(self, command: Command) -> None:
        pool = self._control if command.path.endswith(("/kill-all", "/rearm")) else self._work
        with contextlib.suppress(RuntimeError):  # this program stops
            pool.submit(self._do, command)

    def _do(self, command: Command) -> None:
        status, value = self._answer(command)
        if len(json.dumps(value)) > MAX_REPLY - 1024:
            status, value = 502, {"error": "the answer is too large"}
        for wait in (0.5, 2.0, 0.0):
            try:
                self._send("result", {"id": command.id, "status": status, "value": value})
                break
            except NodeError:
                self.stopped.wait(wait)
        if command.method == "POST":
            self._news.set()

    def _answer(self, command: Command) -> tuple[int, Any]:
        if time.monotonic() >= command.deadline:
            return 410, {"error": "the action expired before this node could start it"}
        try:
            body = allowed(command.method, command.path, command.body)
        except (LookupError, TypeError):
            return 404, {"error": "this node does not permit the request"}
        try:
            base, stream, after = command.path.partition("/events?after=")
            if stream:
                events, complete = self._local.events(int(after), base)
                return 200, {"events": events[:MAX_EVENTS], "complete": complete and len(events) <= MAX_EVENTS}
            return self._local.call(command.method, command.path, body)
        except NodeError as error:
            return 502, {"error": str(error)}
        except Exception as error:  # the hub must get an answer; the text can have local data
            return 500, {"error": f"the node failed: {type(error).__name__}"}

    def _get(self, path: str) -> Any:
        status, value = self._local.call("GET", path, None)
        if status != 200:
            raise NodeError(f"status {status}")
        return value

    def _report(self) -> None:
        last, sent = None, 0.0
        while not self.stopped.is_set():
            self._news.clear()
            try:
                found: dict[str, Any] = {"workspaces": survey(self._get)}
            except Exception as error:
                self._say("unop", f"unop does not answer: {error if isinstance(error, NodeError) else type(error).__name__}")
                found = {"error": True}
            else:
                self._say("unop", "unop answers")
            if found != last or time.monotonic() - sent > FULL_REPORT_S:
                with contextlib.suppress(NodeError):  # the poll shows this problem
                    self._send("report", found)
                    last, sent = found, time.monotonic()
                    self._say("hub", "connected")  # the first poll can take HOLD_S
            self._news.wait(REPORT_S)

    def close(self) -> None:
        self.stopped.set()
        self._news.set()
        for pool in (self._control, self._work):
            pool.shutdown(wait=False, cancel_futures=True)
        self._local.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="unop-hub-node", description="Connect this server to a hub. It opens no port. Stop with Ctrl-C.")
    parser.add_argument("--hub", required=True, metavar="URL", help="https://hub.example.com, or http:// for this computer")
    parser.add_argument("--token-ref", required=True, metavar="REF", help="env://NAME or file:///path: the token of this node")
    parser.add_argument("--root", type=Path, help="directory of the default workspace. It needs the package unop-daemon, but no daemon")
    parser.add_argument("--workspace", action="append", default=[], metavar="NAME=PATH", help="add a named workspace. You can repeat this option")
    parser.add_argument("--daemon", metavar="URL", help="address of a unop-daemon. It has its own workspaces")
    parser.add_argument("--daemon-token-ref", metavar="REF", default=f"file://{directory()}/daemon.token")
    parser.add_argument("--tls-ca", default="", metavar="FILE", help="CA of the hub, if it has a private certificate")
    parser.add_argument("--tls-cert", default="", metavar="FILE", help="certificate of this node, if the hub asks for one")
    parser.add_argument("--tls-key", default="", metavar="FILE")
    args = parser.parse_args(argv)
    if bool(args.daemon) == bool(args.root or args.workspace):
        parser.error("use --daemon, or --root and --workspace")
    try:
        hub = Hub("hub", NodeTable(url=args.hub, token_ref=args.token_ref, tls_ca=args.tls_ca, tls_cert=args.tls_cert, tls_key=args.tls_key))
        make: Callable[[], Local] = (lambda: WorkspaceLocal(args.root, args.workspace)) if not args.daemon else \
            (lambda: DaemonLocal(args.daemon, args.daemon_token_ref))
        agent = Agent(hub, make())
    except HubError as error:
        print(f"unop-hub-node: {error}", file=sys.stderr)
        return 1

    def stop(*_: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    # A signal must not interrupt an exchange with the hub: that can lose the signal. The main thread only waits.
    work = threading.Thread(target=agent.run, daemon=True)
    try:
        with contextlib.suppress(KeyboardInterrupt):
            work.start()
            while work.is_alive():
                work.join(1)
    finally:
        for number in (signal.SIGINT, signal.SIGTERM):  # a second signal must not leave a child without a parent
            signal.signal(number, signal.SIG_IGN)
        agent.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
