"""Outbound nodes: the node calls the hub, thus the node has no listening port.

The hub keeps a queue for each node. A poll of the node takes the actions. The hub gives each action at most one time and
drops an action that is older than its limit. The actions that wait are in SQLite, thus they survive a restart of the hub.
"""

import contextlib
import hmac
import json
import math
import os
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .federation import HubNode
from .nodes import READ_S, STOP_ALL, Config, Event, HubError, Node, NodeError, NodeTable, event
from .slots import Slots

HOLD_S = 25.0  # maximum duration of one poll
OFFLINE_S = HOLD_S + 15
MAX_QUEUE = 100  # actions. The connections of the clients limit the reads
MAX_CALLS = 12  # connections of one node: two polls, a report, and the results of the threads in agent.py
MIN_TOKEN = 32


class Queue:
    """The actions that wait for a node: ~/.config/unop/hub_queue.db. A read does not go here, because its client is gone after a restart.

    The body is not redacted, because the node needs it. The file is for the owner only, and SQLite clears a deleted row.
    """

    def __init__(self, path: Path) -> None:
        try:
            with contextlib.suppress(FileExistsError):
                os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            if path.stat().st_mode & 0o077:
                raise HubError(f"other users can read {path}. Use chmod 600")
            self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=5)
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute("PRAGMA synchronous = FULL")
            self._db.execute("PRAGMA secure_delete = ON")
            self._db.execute("CREATE TABLE IF NOT EXISTS commands (id TEXT PRIMARY KEY, node TEXT NOT NULL, method TEXT NOT NULL,"
                             " path TEXT NOT NULL, body TEXT NOT NULL, deadline REAL NOT NULL)")
        except (OSError, sqlite3.Error) as error:
            raise HubError(f"{path}: {error}") from error
        self._lock = threading.Lock()

    def add(self, node: str, command: "Command") -> None:
        with self._lock:
            self._db.execute("INSERT INTO commands VALUES (?, ?, ?, ?, ?, ?)",
                             (command.id, node, command.method, command.path, json.dumps(command.body), command.deadline))

    def remove(self, command: "Command") -> bool:
        """False: a different hub took it. Thus an action goes to the node one time at most."""
        with self._lock:
            return self._db.execute("DELETE FROM commands WHERE id = ?", (command.id,)).rowcount == 1

    def load(self, node: str) -> list["Command"]:
        with self._lock:
            rows = self._db.execute("SELECT id, method, path, body, deadline FROM commands WHERE node = ? ORDER BY rowid", (node,)).fetchall()
        found = []
        for id, method, path, body, deadline in rows:
            command = Command(method, path, json.loads(body), 0)
            command.id, command.deadline = id, deadline
            found.append(command)
        return found


class Command:
    def __init__(self, method: str, path: str, body: Any, ttl_s: float) -> None:
        self.id = secrets.token_hex(8)
        self.method, self.path, self.body = method, path, body
        self.deadline = time.time() + ttl_s  # the time of day, because it must stay correct after a restart
        self.taken = False
        self.dropped: str | None = None
        self.answer: tuple[int, Any] | None = None


def _workspace(path: str) -> str:
    """The name in the address. Empty: the default workspace."""
    parts = path.split("/")
    return parts[3] if parts[2] == "workspaces" and len(parts) > 4 else ""


class OutboundNode(Node):
    def __init__(self, name: str, table: NodeTable, store: Queue | None = None) -> None:
        super().__init__(name, table)
        self.slots = Slots(MAX_CALLS)
        self._store = store
        self._ttl_s = table.command_ttl_s
        self._changed = threading.Condition()
        self._queue: list[Command] = store.load(name) if store else []
        self._taken: dict[str, Command] = {}
        self._poll = 0
        self._contact = -math.inf
        self._expired = 0

    def _address(self, url: str) -> None:
        if url:
            raise HubError(f"node {self.name}: an outbound node has no url, because it calls the hub")

    @property
    def online(self) -> bool:
        return time.monotonic() - self._contact < OFFLINE_S

    # Calls of the hub.

    def call(self, method: str, path: str, body: Any = None, *, seconds: float = READ_S) -> tuple[int, Any]:
        """Put the request in the queue and wait for its result. An action stays in the queue until its limit."""
        read = method == "GET"
        command = Command(method, path, body, seconds if read else self._ttl_s)
        end = time.monotonic() + seconds
        with self._changed:
            self._clean()
            if read and not self.online:
                raise NodeError("the node is offline", sent=False)
            if path == STOP_ALL or path.endswith("/kill-all"):  # an older action, for example rearm, must not come after the stop
                self._drop([item for item in self._queue if path == STOP_ALL or _workspace(item.path) == _workspace(path)],
                           "'stop all' replaced this action")
            elif not read and sum(item.method != "GET" for item in self._queue) >= MAX_QUEUE:
                raise NodeError("the queue of this node is full", sent=False)
            if self._store and not read:
                try:
                    self._store.add(self.name, command)
                except sqlite3.Error as error:
                    raise NodeError(f"the hub cannot save the action: {error}", sent=False) from None
            self._queue.append(command)
            self._changed.notify_all()
            while command.answer is None and not command.dropped and (command.taken or self.online) \
                    and (left := end - time.monotonic()) > 0:
                self._changed.wait(left)
            if command.answer is None:
                self._taken.pop(command.id, None)
                if command.dropped:
                    raise NodeError(command.dropped, sent=False)
                if command.taken:
                    raise NodeError("no answer in time")
                if read:
                    self._drop([command], "")
                    raise NodeError("no answer in time", sent=False)
                raise NodeError(f"the node is offline. The action waits in the queue for a maximum of {self._ttl_s} s")
        self._check(command.answer[0])
        return command.answer

    def _drop(self, commands: Iterable[Command], reason: str) -> None:
        for command in list(commands):
            if command in self._queue:
                self._queue.remove(command)
                self._forget(command)
                command.dropped = reason or "dropped"
        self._changed.notify_all()

    def _forget(self, command: Command) -> bool:
        """Remove the action from the file. False: do not send it."""
        if self._store is None or command.method == "GET":
            return True
        try:
            return self._store.remove(command)
        except sqlite3.Error:  # it could go to the node again after a restart
            return False

    def _clean(self) -> None:
        old = [command for command in self._queue if command.deadline <= time.time()]
        self._expired += sum(command.method != "GET" for command in old)
        self._drop(old, "the action expired before the node called the hub")

    # Calls of the node.

    def take(self, gone: Callable[[], bool], hold_s: float = HOLD_S) -> list[dict[str, Any]]:
        """Wait for actions and give them away. A newer poll of the same node ends this one. gone: the connection is lost."""
        end = time.monotonic() + hold_s
        with self._changed:
            self._poll += 1
            mine = self._poll
            self._contact = time.monotonic()
            self._changed.notify_all()
            while not self._closed and self._poll == mine:
                self._clean()
                if self._queue:
                    if gone():
                        self._contact = -math.inf
                        self._changed.notify_all()
                        return []
                    found, self._queue = self._queue, []
                    lost = [command for command in found if not self._forget(command)]
                    for command in lost:
                        command.dropped = "the hub could not take the action from its queue"
                    found = [command for command in found if command not in lost]
                    for command in found:
                        command.taken = True
                        self._taken[command.id] = command
                    self._changed.notify_all()
                    return [{"id": command.id, "method": command.method, "path": command.path, "body": command.body,
                             "ttl_s": command.deadline - time.time()} for command in found]
                if (left := end - time.monotonic()) <= 0:
                    self._contact = time.monotonic()
                    break
                self._changed.wait(left)
            return []

    def finish(self, id: object, status: object, value: Any) -> bool:
        """Keep the result of an action that this node took. False: nobody waits for it."""
        if type(status) is not int or not 100 <= status <= 599:
            raise ValueError("status")
        with self._changed:
            command = self._taken.pop(id, None) if isinstance(id, str) else None
            if command is None:
                return False
            command.answer = status, value
            self._changed.notify_all()
            return True

    def report(self, value: Mapping[str, Any]) -> None:
        with self._changed:
            self._contact = time.monotonic()
        if "error" in value:
            self.error = "unop does not answer on the node"
            return
        self._keep(value.get("workspaces"))

    # Node.

    def status(self) -> dict[str, Any]:
        error = self.error if self.online else "the node is offline: it does not call the hub"
        with self._changed:
            self._clean()
            waiting = sum(command.method != "GET" for command in self._queue)
        return super().status() | {"mode": "outbound", "error": error, "reachable": error is None, "queued": waiting,
                                   "expired": self._expired}

    def events(self, after: int, seconds: float, base: str = "/api") -> tuple[list[Event], bool]:
        value = self.get(f"{base}/events?after={after}", seconds=seconds)
        try:
            return [event(*row) for row in value["events"]], value["complete"] is True
        except (KeyError, TypeError, ValueError):
            raise NodeError("the list of events is not valid") from None

    def follow(self) -> None:
        """The node sends reports."""

    def close(self) -> None:
        super().close()
        with self._changed:
            self._changed.notify_all()


def load(config: Config, store: Queue | None = None) -> list[Node]:
    return [HubNode(name, table) if table.kind == "hub" else OutboundNode(name, table, store) if table.mode == "outbound" else Node(name, table)
            for name, table in config.nodes.items()]


def identify(nodes: Sequence[Node], value: str, operator: str) -> OutboundNode | None:
    """Return the outbound node that has this token. A weak or shared token identifies no node."""
    found = []
    for node in nodes:
        try:
            token = node.token()
        except NodeError:
            continue
        if hmac.compare_digest(token.encode(), value.encode()):
            found.append(node)
    if len(found) != 1 or len(value) < MIN_TOKEN or hmac.compare_digest(value.encode(), operator.encode()):
        return None
    return found[0] if isinstance(found[0], OutboundNode) else None
