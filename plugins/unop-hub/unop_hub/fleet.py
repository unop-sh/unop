"""The numbers of GET /metrics. The hub knows a run from the last report of its server, thus a state between two reports is not in them."""

import threading
from collections import Counter as Count
from collections.abc import Sequence
from typing import Any

from unop_ui.metrics import Counter, Family, Histogram, Sample

from .channel import OutboundNode
from .nodes import Node
from .slots import Slots

ENDED = {"SUCCEEDED", "FAILED", "ROLLED_BACK"}
MAX_NAMES = 2000  # the names of workflows and steps come from the servers. The next ones have the label "other"


class Fleet:
    def __init__(self, nodes: Sequence[Node]) -> None:
        self._nodes = nodes
        self._lock = threading.Lock()
        self._names: set[str] = set()
        self._seen: dict[str, dict[tuple[str, str], tuple[str, dict[str, int]]]] = {}  # for each node: the last state and the failed steps of each run
        self._runs, self._steps = Counter("node", "workspace", "workflow", "state"), Counter("node", "workspace", "workflow", "step")
        self._exec, self._wait = Histogram("node", "workspace", "workflow"), Histogram("node", "workspace", "workflow")

    def _name(self, workflow: str) -> str:
        if workflow not in self._names and len(self._names) >= MAX_NAMES:
            return "other"
        self._names.add(workflow)
        return workflow

    def _look(self, node: Node) -> None:
        old, new = self._seen.get(node.name, {}), {}
        for run in node.runs:
            key, state = (run["node"], run["run_id"]), run["state"]
            before, known = old.get(key, (None, {}))
            new[key] = state, run["failed_steps"]
            if new[key] == (before, known):
                continue
            place = run["node"], run["workspace"], self._name(run["workflow"])
            for step, count in run["failed_steps"].items():
                if count > known.get(step, 0):
                    self._steps.add(*place, self._name(step), count=count - known.get(step, 0))
            if before == state:
                continue
            if before is None:
                self._runs.add(*place, "RUNNING")
            if state != "RUNNING":
                self._runs.add(*place, state)
            if state in ENDED and before not in ENDED | {"ROLLING_BACK"}:
                for histogram, name in ((self._exec, "exec_ms"), (self._wait, "wait_ms")):
                    if run[name] is not None:
                        histogram.add(*place, ms=run[name])
        self._seen[node.name] = new

    def metrics(self, clients: Slots, laptops: int | None) -> list[Family]:
        with self._lock:
            for node in self._nodes:
                self._look(node)
            totals = self._runs.samples(), self._exec.samples(), self._wait.samples(), self._steps.samples()
        rows = [row for node in self._nodes for row in node.rows()]
        servers = [row for row in rows if row.get("kind") == "server"]
        away = [node for node in self._nodes if isinstance(node, OutboundNode)]

        def now(state: str) -> list[Sample]:
            found = Count((run["node"], run["workspace"], run["workflow"]) for node in self._nodes for run in node.runs if run["state"] == state)
            return [Sample(dict(zip(("node", "workspace", "workflow"), key)), value) for key, value in sorted(found.items())] or [Sample({}, 0)]

        def each(key: str, chosen: Sequence[dict[str, Any]]) -> list[Sample]:
            return [Sample({"node": row["name"]}, float(row.get(key) or 0)) for row in chosen]

        return [
            Family("unop_runs_total", "counter", "Runs that came to a state. RUNNING: runs that started", totals[0]),
            Family("unop_runs_waiting_approval", "gauge", "Runs that wait for a decision now", now("WAITING_APPROVAL")),
            Family("unop_runs_needs_operator", "gauge", "Runs that a person must settle now", now("NEEDS_OPERATOR")),
            Family("unop_step_failures_total", "counter", "Attempts of a step that failed", totals[3]),
            Family("unop_run_exec_ms", "histogram", "Working time of the ended runs in milliseconds", totals[1]),
            Family("unop_run_wait_ms", "histogram", "Time that the ended runs waited for a person, in milliseconds", totals[2]),
            Family("unop_hub_nodes", "gauge", "Servers of this hub and of the hubs below it", [Sample({}, len(servers))]),
            Family("unop_hub_nodes_online", "gauge", "Servers that answer", [Sample({}, sum(row["reachable"] for row in servers))]),
            Family("unop_hub_node_up", "gauge", "1: this server or hub answers", each("reachable", rows)),
            Family("unop_hub_node_halted", "gauge", "1: a workspace of this server is stopped", each("halted", rows)),
            Family("unop_hub_queued_actions", "gauge", "Actions that wait for an outbound node", each("queued", [row for row in servers if row.get("mode") == "outbound"])),
            Family("unop_hub_outbound_slots_used", "gauge", "Connections that an outbound node uses now. Clients cannot take them",
                   [Sample({"node": node.name}, node.slots.used) for node in away] or [Sample({}, 0)]),
            Family("unop_hub_client_slots_used", "gauge", "Connections of browsers and programs now", [Sample({}, clients.used)]),
            Family("unop_hub_client_slots_limit", "gauge", "The limit of these connections", [Sample({}, clients.limit)]),
            Family("unop_hub_client_refused_total", "counter", "Requests that got status 503 because all places were used", [Sample({}, clients.refused)]),
            *([] if laptops is None else [Family("unop_active_remote_sessions", "gauge", "Leases of remote computers that are active now", [Sample({}, laptops)])])]
