"""Questions about the runs of all nodes. Fixed filters only: no SQL comes from the network."""

import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from .federation import HubNode, join
from .nodes import MAX_RUNS, Node, NodeError, each, finite, metrics

FILTERS = ("node", "workspace", "workflow", "state", "step", "since", "until", "group_by", "duration")
GROUPS = ("node", "workspace", "workflow", "state", "step", "day")
FAILED = {"FAILED", "ROLLBACK_FAILED", "NEEDS_OPERATOR", "FAILED_CLEAN", "FAILED_DIRTY"}
MAX_DETAILS = 200  # maximum number of runs for each workspace that a question about steps reads
NODE_S = 20.0


class QueryError(Exception):
    """The question is not valid."""


def _time(name: str, text: str) -> float:
    """Unix seconds, or an ISO 8601 date. Without a zone, the date is UTC."""
    try:
        value = float(text) if text.replace(".", "", 1).isdigit() else datetime.fromisoformat(text)
        if isinstance(value, datetime):
            value = (value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp()
        return value
    except (ValueError, OverflowError) as error:
        raise QueryError(f"{name} must be Unix seconds or an ISO 8601 date") from error


def run(nodes: Sequence[Node], filters: Mapping[str, str]) -> dict[str, Any]:
    """Return one row for each group: count, failures, latency, and tokens. duration=1 reads the duration of the runs from their events.

    With step, or group_by=step, the unit is a step attempt. Else it is a run. A duration includes the time that a run
    waited for a person.
    """
    if wrong := filters.keys() - set(FILTERS):
        raise QueryError(f"unknown filter {sorted(wrong)[0]}. Use {', '.join(FILTERS)}")
    group = filters.get("group_by")
    if group is not None and group not in GROUPS:
        raise QueryError(f"group_by must be one of {', '.join(GROUPS)}")
    if filters.get("duration", "0") not in ("0", "1"):
        raise QueryError("duration must be 0 or 1")
    steps, duration = "step" in filters or group == "step", filters.get("duration") == "1"
    if steps and duration:
        raise QueryError("a duration is available for runs only, not for steps")
    since = _time("since", filters["since"]) if "since" in filters else 0.0
    until = _time("until", filters["until"]) if "until" in filters else float("inf")
    asked = dict(filters)
    if "node" in filters:
        head, _, below = filters["node"].partition(".")
        nodes = [node for node in nodes if node.name == head and (not below or isinstance(node, HubNode) and node.member(below))]
        if not nodes:
            raise QueryError("no such node")
        del asked["node"]
        if below:
            asked["node"] = below
    hubs = [node for node in nodes if isinstance(node, HubNode)]
    nodes = [node for node in nodes if not isinstance(node, HubNode)]

    def read(node: Node) -> tuple[list[dict[str, Any]], bool]:
        deadline = time.monotonic() + NODE_S
        rows: list[dict[str, Any]] = []
        complete = True
        for space in node.list_workspaces():
            if filters.get("workspace", space["name"]) == space["name"]:
                found, all_ = read_workspace(node, space, deadline)
                rows += found
                complete = complete and all_
        return rows, complete

    def read_workspace(node: Node, space: Mapping[str, Any], deadline: float) -> tuple[list[dict[str, Any]], bool]:
        listed = node.list_runs(space)
        complete = len(listed) < MAX_RUNS or listed[MAX_RUNS - 1]["created_at"] < since  # older rows after it need a person
        rows = [row for row in listed if since <= row["created_at"] < until and filters.get("workflow", row["workflow"]) == row["workflow"]]
        if not steps:
            rows = [row for row in rows if filters.get("state", row["state"]) == row["state"]]
            if duration:
                spans, ended = node.spans(space, max(deadline - time.monotonic(), 2.0))
                complete = complete and ended
                rows = [row | {"span": spans.get(row["run_id"], (None, None))} for row in rows]
            return rows, complete
        units = []
        for index, row in enumerate(rows):
            if index >= MAX_DETAILS or time.monotonic() > deadline:
                complete = False
                break
            for step in node.run(row["run_id"], space["name"])["steps"]:
                name, state = str(step.get("step")), str(step.get("state"))
                if not name.startswith(("undo:", "hook:")) and filters.get("step", name) == name and filters.get("state", state) == state:
                    units.append(row | metrics(step) | {"step": name, "state": state})
        return units, complete

    groups: dict[str, list[dict[str, Any]]] = {}
    sources = []
    for node, answer in zip(nodes, each(nodes, read)):
        failed = isinstance(answer, NodeError)
        sources.append({"node": node.name, "complete": False if isinstance(answer, NodeError) else answer[1],
                        "error": str(answer) if failed else None})
        for row in [] if isinstance(answer, NodeError) else answer[0]:
            key = "all" if group is None else row[group] if group != "day" else \
                datetime.fromtimestamp(row["created_at"], UTC).date().isoformat()
            groups.setdefault(key, []).append(row)
    if group is None:
        groups.setdefault("all", [])
    result = []
    for key, rows in sorted(groups.items()):
        line: dict[str, Any] = {"group": key, "count": len(rows), "failures": sum(row["state"] in FAILED for row in rows)}
        spans = [row["duration_ms"] for row in rows if row["duration_ms"] is not None]
        line["duration_ms"] = {"known": len(spans), "average": finite(sum(spans) / len(spans)) if spans else None, "maximum": max(spans, default=None)}
        line |= {name: sum(row[name] or 0 for row in rows) for name in ("input_tokens", "output_tokens")}
        line["models"] = sorted({model for row in rows for model in (row["reported_model"] or "").split(", ") if model})
        if duration:
            times = [end - start for start, end in (row["span"] for row in rows) if start is not None and end is not None]
            line["duration_s"] = {"known": len(times), "average": finite(sum(times) / len(times)) if times else None,
                                  "maximum": finite(max(times)) if times else None}
        result.append(line)
    if hubs:
        shares: dict[str, list[dict[str, Any]]] = {line["group"]: [line] for line in result}
        for hub, share in zip(hubs, each(hubs, lambda node: node.ask(asked) if isinstance(node, HubNode) else {})):
            if isinstance(share, NodeError):
                sources.append({"node": hub.name, "complete": False, "error": str(share)})
                continue
            sources += share["nodes"]
            for line in share["rows"]:
                shares.setdefault(line["group"], []).append(line)
        result = [join(lines) for _, lines in sorted(shares.items())]
    return {"unit": "step" if steps else "run", "rows": result, "nodes": sources,
            "complete": all(source["complete"] for source in sources)}
