"""The OpenAPI document of the hub: GET /api/openapi.json. A test compares it with the addresses in server.py."""

from typing import Any

from unop_ui.openapi import ANY, COUNT, FLAG, MAYBE_TEXT, NO_BODY, PAGE, SHARED, TEXT, below, document, items, op, record, ref, ui

from . import query

NODE = {key: value | {"errors": (*value["errors"], 502)} for key, value in (SHARED | {
    "GET /runs": op("The newest runs of the workspace, and each run that needs a person", items(ref("Run"))),
    "GET /approvals": op("The open approvals of the workspace", items(ref("Approval"))),
    "GET /panels/studio/graph": op("The graph of a workflow, if the server has the panel studio", {"type": "object"}, query={"path!": TEXT}, errors=(409,))}).items()}
CHANNEL = " (for the program unop-hub-node, with the token of an outbound node and without an Origin header)"
TABLE = PAGE | below("/api/nodes/{node}", NODE) | below("/api/nodes/{node}/workspaces/{workspace}", NODE) | {
    "GET /api/fleet": op("The state of all servers, their open approvals, and their newest runs in one answer. A run that needs a person is always in it", ref("Fleet"),
                         query={"limit": COUNT | {"default": 500, "description": "The number of the newest runs"}}, errors=(400,)),
    "GET /api/nodes": op("The state of each server", items(ref("Node"))),
    "GET /api/runs": op("The runs of all servers, newest first", items(ref("Run"))),
    "GET /api/approvals": op("The open approvals of all servers", items(ref("Approval"))),
    "GET /api/nodes/{node}/plugins": op("The installed plugins of the server", items(ref("Plugin")), errors=(502,)),
    "POST /api/nodes/{node}/workspaces/kill-all": op("Stop all workspaces of the server", {"type": "object"}, body=NO_BODY, more={207: {"type": "object"}}, errors=(502,)),
    "GET /api/query": op("Count runs or step attempts of all servers", record(
        {"unit": {"enum": ["run", "step"]}, "rows": items({"type": "object"}), "nodes": items({"type": "object"}), "complete": FLAG}), errors=(400,), query={
            name: {"group_by": {"enum": list(query.GROUPS)}, "duration": {"enum": ["0", "1"]}}.get(name, TEXT) for name in query.FILTERS}),
    "GET /api/ui": ui(sql=FLAG),
    "POST /api/kill-all": op("Stop all servers. Status 207: one did not confirm", ref("StoppedAll"), body=NO_BODY, more={207: ref("StoppedAll")}),
    "POST /api/sql": op("Run one SELECT on the journal of sql_root. Status 403: the operator did not set it", record({"rows": items(ANY)}),
                        body=record({"statement": TEXT})),
    "POST /node/poll": op("Wait for actions" + CHANNEL, record({"commands": items({"type": "object"})}), body=NO_BODY),
    "POST /node/report": op("Send the state of the node" + CHANNEL, record({"ok": FLAG}), body=NO_BODY),
    "POST /node/result": op("Send the result of an action" + CHANNEL, record({"ok": FLAG}), body=record({"id": TEXT, "status": COUNT, "value": ANY}))}


def build(cookie: str = "unop_hub_PORT") -> dict[str, Any]:
    return document("unop-hub", "One console for several unop servers. An answer below /api/nodes/{node} comes from that server. A server of a hub below this one has the name hub.server.", cookie, TABLE, {
        "Node": record({"name": TEXT, "kind": {"enum": ["server", "hub"]}, "hub": MAYBE_TEXT | {"description": "The hub that has this node. null: this hub"}, "mode": {"enum": ["direct", "outbound"]}, "url": TEXT, "reachable": FLAG, "error": MAYBE_TEXT,
                        "last_answer": {"type": ["number", "null"]}, "halted": FLAG, "workspaces": items(ref("Workspace")), "runs": COUNT, "approvals": COUNT},
                       queued=COUNT, expired=COUNT, id=TEXT | {"description": "Of a hub: a new one after each start"}),
        "Fleet": record({"id": TEXT, "nodes": items(ref("Node")), "runs": items(ref("Run")), "approvals": items(ref("Approval"))}),
        "StoppedAll": record({"all_stopped": FLAG, "nodes": items(record({"node": TEXT, "stopped": {"type": ["boolean", "null"]}, "detail": TEXT}))})})
