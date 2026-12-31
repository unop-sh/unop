"""A hub below this hub: [nodes.<name>] with kind = "hub". Its servers get the names <hub>.<server>, on each level.

The hub below is untrusted, as a server is. It keeps its own tokens, queues, and limits. This hub sends each action to it, with the name of the user.
"""

import re
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlencode

from .nodes import NAME, READ_S, STOP_ALL, HubError, Node, NodeError, NodeTable, _spaces, finite

PATH = re.compile(r"[a-z0-9][a-z0-9_-]*(?:\.[a-z0-9][a-z0-9_-]*){0,3}", re.A)  # four levels of hubs
FLEET_RUNS = 2000  # the newest runs of a hub that the hub above reads. Runs that need a person are always there
MAX_MEMBERS = 2000
QUERY_S = 30.0
WRONG = "the fleet of the hub has a wrong form"


def _count(value: Any) -> int:
    return value if type(value) is int and 0 <= value < 1e15 else 0


class Member(Node):
    """A server or a hub below a hub. Each request goes through that hub."""

    def __init__(self, hub: Node, name: str, spaces: list[dict[str, Any]]) -> None:
        self.name, self._hub, self._path, self.workspaces = f"{hub.name}.{name}", hub, f"/api/nodes/{name}", spaces

    def call(self, method: str, path: str, body: Any = None, *, seconds: float = READ_S) -> tuple[int, Any]:
        return self._hub.call(method, self._path + path.removeprefix("/api"), body, seconds=seconds)

    def wake(self) -> None:
        self._hub.wake()


class HubNode(Node):
    peer = "the hub below"
    own = ""  # the ID of this hub. The server sets it

    def __init__(self, name: str, table: NodeTable) -> None:
        if table.mode != "direct":
            raise HubError(f'node {name}: kind = "hub" needs a url. A hub cannot be outbound')
        super().__init__(name, table)
        self._id = ""
        self._members: dict[str, dict[str, Any]] = {}  # the name on that hub: its status

    def call(self, method: str, path: str, body: Any = None, *, seconds: float = READ_S) -> tuple[int, Any]:
        return super().call(method, "/api/kill-all" if path == STOP_ALL else path, body, seconds=seconds)

    def member(self, name: str) -> Node | None:
        return Member(self, name, self._members[name]["workspaces"]) if name in self._members else None

    def refresh(self) -> None:
        try:
            self._keep(self.get(f"/api/fleet?limit={FLEET_RUNS}"))
        except NodeError as error:
            self.error = str(error)

    def _keep(self, value: Any) -> None:
        if not isinstance(value, dict) or not all(isinstance(value.get(key), list) for key in ("nodes", "runs", "approvals")) or not isinstance(value.get("id"), str):
            raise NodeError(WRONG)
        self._id = value["id"]  # also for a circle: then each hub of it can see it
        members = [self._member(row) for row in value["nodes"][:MAX_MEMBERS]]
        if self.own in {value["id"], *(row["id"] for row in members)}:
            raise NodeError("this hub is below that hub. Remove one of the two tables: a circle has no end")
        known = {row["name"]: row for row in members}
        runs = [run for row in value["runs"] for run in self._runs([row], self._space(row, known), self._name(row))]
        approvals = [item for row in value["approvals"] for item in self._approvals([row], self._space(row, known), self._name(row))]
        self._members = known
        self.runs, self.approvals = runs, approvals
        self._good()

    def _member(self, row: Any) -> dict[str, Any]:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str) or not PATH.fullmatch(row["name"]):
            raise NodeError(WRONG)
        words = {key: row.get(key) if isinstance(row.get(key), str) else None for key in ("url", "error", "hub", "id")}
        last = row.get("last_answer")
        return {"name": row["name"], "kind": "hub" if row.get("kind") == "hub" else "server", "mode": "outbound" if row.get("mode") == "outbound" else "direct",
                "url": words["url"] or "", "error": words["error"], "hub": words["hub"], "id": words["id"] or "", "reachable": row.get("reachable") is True,
                "last_answer": last if isinstance(last, (int, float)) and not isinstance(last, bool) and 0 <= last < 1e11 else None,
                "halted": row.get("halted") is True, "workspaces": _spaces(row["workspaces"]) if row.get("workspaces") else [],
                **{key: _count(row.get(key)) for key in ("runs", "approvals", "queued", "expired")}}

    def _name(self, row: Mapping[str, Any]) -> str:
        return f"{self.name}.{row['node']}"

    @staticmethod
    def _space(row: Any, known: Mapping[str, Any]) -> str:
        if not isinstance(row, dict) or not isinstance(row.get("node"), str) or row["node"] not in known or not isinstance(row.get("workspace"), str) or not NAME.fullmatch(row["workspace"]):
            raise NodeError(WRONG)
        return str(row["workspace"])

    def status(self) -> dict[str, Any]:
        servers = [row for row in self._members.values() if row["kind"] == "server"]
        return super().status() | {"kind": "hub", "id": self._id, "halted": bool(servers) and all(row["halted"] for row in servers),
                                   **{key: sum(row[key] for row in servers) for key in ("runs", "approvals", "queued", "expired")}}

    def rows(self) -> list[dict[str, Any]]:
        """This hub, then everything below it. Without an answer of this hub, the state of the others is not known."""
        lost = {} if self.error is None else {"reachable": False, "error": f"the hub {self.name} does not answer"}
        return [self.status(), *(row | {"name": f"{self.name}.{row['name']}", "hub": f"{self.name}.{row['hub']}" if row["hub"] else self.name} | lost
                                 for row in self._members.values())]

    def ask(self, filters: Mapping[str, str]) -> dict[str, Any]:
        """The answer of /api/query of that hub. The names of its servers get the name of this one in front."""
        value = self.get(f"/api/query?{urlencode(filters)}", seconds=QUERY_S)
        try:
            rows = [{"group": f"{self.name}.{row['group']}" if filters.get("group_by") == "node" else str(row["group"]), "models": [str(item) for item in row["models"]],
                     **{key: _count(row[key]) for key in ("count", "failures", "input_tokens", "output_tokens")},
                     **{key: _times(row[key]) for key in ("duration_ms", "duration_s") if key in row}} for row in value["rows"]]
            nodes = [{"node": f"{self.name}.{row['node']}", "complete": row["complete"] is True, "error": None if row["error"] is None else str(row["error"])} for row in value["nodes"]]
        except (KeyError, TypeError, ValueError):
            raise NodeError("the answer to the question has a wrong form") from None
        return {"rows": rows, "nodes": nodes}


def _times(value: Mapping[str, Any]) -> dict[str, Any]:
    known = _count(value["known"])
    return {"known": known, "average": finite(float(value["average"])) if known else None, "maximum": finite(float(value["maximum"])) if known else None}


def _join_times(parts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    parts = [part for part in parts if part["known"]]
    known = sum(part["known"] for part in parts)
    return {"known": known, "average": finite(sum(part["average"] * part["known"] for part in parts) / known) if known else None,
            "maximum": max((part["maximum"] for part in parts), default=None)}


def join(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """One row for one group that several hubs counted."""
    return {"group": rows[0]["group"], **{key: sum(row[key] for row in rows) for key in ("count", "failures", "input_tokens", "output_tokens")},
            "models": sorted({model for row in rows for model in row["models"]}),
            **{key: _join_times([row[key] for row in rows]) for key in ("duration_ms", "duration_s") if key in rows[0]}}
