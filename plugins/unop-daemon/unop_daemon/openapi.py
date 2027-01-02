"""The OpenAPI document of the daemon: GET /api/openapi.json. A test compares it with the addresses in server.py."""

from typing import Any

from unop_ui.openapi import COUNT, FLAG, NO_BODY, PAGE, SHARED, TEXT, below, document, items, op, record, ref, ui

NAMES = items(TEXT)
NAMED = record({"name": TEXT, "text": TEXT})
SIGNED = {"X-Unop-Timestamp!": TEXT | {"description": "Unix time in seconds. The limit is 5 minutes"},
          "X-Unop-Signature!": TEXT | {"description": "sha256= and the hexadecimal HMAC-SHA256 of <timestamp>.<body>"}}
HOOK = op("Start the workflow of a webhook. The body becomes ctx.vars['event']. Without a valid signature: 401", ref("Started"), 202, body=NO_BODY,
          headers=SIGNED, public=True, errors=(401, 404, 429),
          more={409: {"anyOf": [ref("Started"), ref("Error")], "description": "NOT_ACCEPTED, or a delivery that came before"},
                503: {"anyOf": [ref("Started"), ref("Error")], "description": "No run started, for example after 'Stop everything'. Send it again later"}})
WORKSPACE = SHARED | {
    "GET /runs": op("The newest runs, and each run that needs a person", items(ref("Run")), query={"limit": COUNT | {"default": 50, "minimum": 1, "maximum": 500}}, errors=(400,)),
    "POST /workflows": op("Make a folder with a workflow from a template. It runs nothing and accepts nothing", record({"path": TEXT, "message": TEXT}), 201,
                          body=record({"name": TEXT, "template": TEXT}), errors=(404, 409, 429)),
    "GET /approvals": op("The open approvals of all runs", items(ref("Approval"))),
    "GET /plugins": op("The installed plugins and the IDs that they provide. With path: each ID with its state for that workflow, and the guardrails", {"oneOf": [items(ref("Plugin")), ref("Guard")]},
                       query={"path": TEXT}, errors=(404, 409, 429)),
    "POST /plugins/toggle": op("Switch a plugin, or attach a local pack, in config.toml (workspace) or in [tool.unop] (workflow). It accepts nothing. With users: only an admin",
                               record({"changed": FLAG, "diff": TEXT, "problems": items(TEXT), "message": TEXT}), errors=(400, 404, 409, 429),
                               body=record({"path": TEXT, "scope": {"enum": ["workspace", "workflow"]}, "enabled": FLAG}, plugin=TEXT, pack=TEXT)),
    "GET /panels/{panel}/{call}": op("Read from an installed panel. The panel defines the query and the answer", errors=(400, 409)),
    "POST /panels/{panel}/{call}": op("A change by an installed panel. The operator lists it in the actions of the panel", body={"type": "object"}, errors=(400, 409, 429)),
    "GET /events": op("Server-sent events: journal, and status after a change of halted", TEXT, media="text/event-stream", errors=(400, 503),
                      query={"after": COUNT | {"description": "Send the events after this seq. Default: only new events"}})}
TABLE = PAGE | below("/api", WORKSPACE) | below("/api/workspaces/{workspace}", WORKSPACE) | {
    "GET /api/workspaces": op("The workspaces of this daemon", items(ref("Workspace"))),
    "POST /api/workspaces/kill-all": op("Stop all workspaces. Status 207: one did not confirm", ref("StoppedAll"), body=NO_BODY, more={207: ref("StoppedAll")}),
    "GET /api/templates": op("The templates of 'unop init --list-templates'", items(record({"name": TEXT, "summary": TEXT}))),
    "GET /api/docs": op("The topics of 'unop docs'", NAMES),
    "GET /api/docs/{topic}": op("The text of 'unop docs TOPIC'", NAMED),
    "GET /api/schema": op("The names of 'unop schema'", NAMES),
    "GET /api/schema/{name}": op("A JSON Schema", {"type": "object"}),
    "GET /api/skills": op("The names of 'unop skills'", NAMES),
    "GET /api/skills/{name}": op("The text of 'unop skills NAME'", NAMED),
    "GET /api/ui": ui(first=TEXT),
    "POST /hooks/{hook}": HOOK, "POST /hooks/{workspace}/{hook}": HOOK}


def build(cookie: str = "unop_PORT", title: str = "unop-daemon", hooks: bool = True) -> dict[str, Any]:
    table = {key: value for key, value in TABLE.items() if hooks or value is not HOOK}
    return document(title, f"Workflows, runs, {'approvals, and webhooks' if hooks else 'and approvals'} of one server. /api/... is for the default workspace.", cookie, table, {
        "StoppedAll": record({"message": TEXT, "workspaces": items(record({"workspace": TEXT, "stopped": FLAG, "detail": TEXT}))})})
