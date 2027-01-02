"""The OpenAPI 3.1 document of an unop server, from a table of its addresses. It has the parts that unop-daemon and unop-hub share."""

import re
from collections.abc import Mapping
from typing import Any, get_args

from unop.contracts import RunState

type Schema = dict[str, Any]

TEXT: Schema = {"type": "string"}
NUMBER: Schema = {"type": "number"}
COUNT: Schema = {"type": "integer"}
FLAG: Schema = {"type": "boolean"}
ANY: Schema = {}
MAYBE_TEXT: Schema = {"type": ["string", "null"]}
REASONS = {400: "The request is not valid", 401: "No valid token or cookie", 403: "The Origin header is not permitted, or absent with a cookie. Or the server has users, and this user has no right to do it",
           404: "No such object", 409: "unop refused the request", 411: "Content-Length is necessary", 413: "The body is too large",
           421: "The Host header is not permitted", 429: "Too many active commands", 502: "The node gave no usable answer", 503: "Not available now"}


def ref(name: str) -> Schema:
    return {"$ref": f"#/components/schemas/{name}"}


def items(schema: Schema) -> Schema:
    return {"type": "array", "items": schema}


def record(required: Mapping[str, Schema], **optional: Schema) -> Schema:
    return {"type": "object", "properties": {**required, **optional}, "required": list(required)}


def op(summary: str, result: Schema = ANY, status: int = 200, *, body: Schema | None = None, query: Mapping[str, Schema] | None = None,
       errors: tuple[int, ...] = (), more: Mapping[int, Schema] | None = None, media: str = "application/json", public: bool = False,
       headers: Mapping[str, Schema] | None = None) -> Schema:
    """One operation. A name with ! is necessary."""
    parameters = [{"name": name.rstrip("!"), "in": where, "required": name.endswith("!"), "schema": schema}
                  for where, table in (("query", query), ("header", headers)) for name, schema in (table or {}).items()]
    found: Schema = {"summary": summary, "parameters": parameters, "errors": errors, "public": public, "responses": {
        str(code): {"description": "OK" if code < 300 else "See the body", "content": {media: {"schema": schema}}}
        for code, schema in {status: result, **(more or {})}.items()}}
    if body is not None:
        found["requestBody"] = {"required": bool(body.get("required")), "content": {"application/json": {"schema": body}}}
    return found


STARTED = {"run_id": MAYBE_TEXT, "state": {"type": "string", "enum": [*get_args(RunState.__value__), "NOT_ACCEPTED", "REFUSED", "STARTING"]}}
MAYBE_NUMBER: Schema = {"type": ["number", "null"]}
METRICS: dict[str, Schema] = {"started_at": MAYBE_NUMBER, "ended_at": MAYBE_NUMBER, "duration_ms": MAYBE_NUMBER | {"description": "Wall time: wait_ms plus exec_ms"},
                              "wait_ms": MAYBE_NUMBER | {"description": "A person had to decide or to resume"}, "exec_ms": MAYBE_NUMBER,
                              "input_tokens": MAYBE_NUMBER, "output_tokens": MAYBE_NUMBER, "reported_model": MAYBE_TEXT}
SCHEMAS: dict[str, Schema] = {
    "Error": record({"error": TEXT}),
    "Started": record(STARTED, error=TEXT, command=TEXT, directory=TEXT),
    "DryRun": record(STARTED, dry_run=FLAG, trace=items(ANY), steps=items(record({"step": TEXT, "state": TEXT, "output": ANY})), output=ANY, error=TEXT, command=TEXT, directory=TEXT),
    "Run": record({"run_id": TEXT, "workflow": TEXT, "state": TEXT, "created_at": NUMBER}, control=MAYBE_TEXT, node=TEXT, workspace=TEXT,
                  failed_steps={"type": "object", "additionalProperties": COUNT, "description": "For each step: how many attempts failed"}, **METRICS),
    "Call": record({"call_id": TEXT, "state": TEXT, "risk": TEXT, "request": {"type": "object"}, "undo": MAYBE_TEXT, "decision": MAYBE_TEXT},
                   agent=FLAG, tokens=COUNT, decided_by=MAYBE_TEXT | {"description": "Who approved or denied it, as in the journal"}),
    "Step": record({"step": TEXT, "state": TEXT, "attempt": COUNT, "error": MAYBE_TEXT, "cached": FLAG, "duration_s": {"type": ["number", "null"]},
                    "calls": items(ref("Call"))}, **METRICS),
    "Gates": record({}, rule=TEXT, distinct=FLAG, progress=items(TEXT), open=items(TEXT), result={"type": ["boolean", "null"]}, error=TEXT,
                    votes=items(record({"gate": TEXT, "granted": FLAG, "principal": TEXT, "evidence": TEXT}))),
    "Approval": record({"approval_id": TEXT, "step": TEXT, "request": {"type": "object"}, "undo": MAYBE_TEXT, "expires_at": NUMBER},
                       says=TEXT, gates={"oneOf": [ref("Gates"), {"type": "null"}]},
                       run_id=TEXT, workflow=TEXT, node=TEXT, workspace=TEXT),
    "RunDetail": record({"run_id": TEXT, "workflow": TEXT, "state": TEXT, "control": MAYBE_TEXT, "created_at": NUMBER, "code_digest": TEXT,
                         "manifest_digest": TEXT, "output": ANY, "error": MAYBE_TEXT, "steps": items(ref("Step")), "approvals": items(ref("Approval")),
                         "steers": items(record({"message": TEXT, "created_at": NUMBER, "state": TEXT}))}, node=TEXT, workspace=TEXT, **METRICS),
    "Event": record({"seq": COUNT, "run_id": TEXT, "type": TEXT, "payload": ANY, "at": NUMBER}),
    "Workflow": record({"name": TEXT, "path": TEXT, "steps": items(TEXT)}, error=TEXT),
    "Plan": record({"workflow": TEXT, "path": TEXT, "code_digest": TEXT, "manifest_digest": TEXT, "steps": items(TEXT), "connections": {"type": "object"},
                    "requests": items({"type": "object"}), "approvals": items({"type": "object"}), "tools": items({"type": "object"}), "undo_handlers": items(TEXT), "undo_functions": items(TEXT),
                    "webhook": {"type": ["object", "null"]}, "proxy": {"type": ["object", "null"]}, "overrides": items({"type": "object"}), "plugins": items({"type": "object"}), "problems": items(TEXT), "warnings": items(TEXT),
                    "runner": MAYBE_TEXT, "subflows": {"type": "object"}, "hooks": items({"type": "object"}), "routes": items({"type": "object"}), "packs": items({"type": "object"}), "aliases": items({"type": "object"}),
                    "folder": {"type": "object"}}, summary=items(record({"title": TEXT, "lines": items(TEXT)}))),
    "Connections": record({"connections": items(record({"name": TEXT, "type": TEXT, "base_url": TEXT, "secret_ref": MAYBE_TEXT, "pack": MAYBE_TEXT, "methods": items(TEXT), "workflows": items(TEXT)})),
                           "packs": items(record({"ref": TEXT, "digest": TEXT, "connections": items(TEXT), "workflows": items(TEXT)}))}),
    "Audit": record({"seq": COUNT, "at": NUMBER, "run_id": TEXT, "workflow": MAYBE_TEXT, "type": TEXT, "actor": MAYBE_TEXT, "detail": MAYBE_TEXT}),
    "Plugin": record({"name": TEXT, "provides": items(TEXT), "source": MAYBE_TEXT, "problem": MAYBE_TEXT}, ref=MAYBE_TEXT, commit=MAYBE_TEXT,
                     changed={"type": ["boolean", "null"]}, plugins=items(ref("PluginState")) | {"description": "With the rules of the operator only"}),
    "PluginState": record({"id": TEXT, "kind": TEXT, "name": TEXT, "entrypoint": MAYBE_TEXT | {"description": "The one that loads"}, "candidates": items(TEXT), "overridden": FLAG,
                           "governed": FLAG | {"description": "False: only a server loads it, and the rules do not apply"}, "used": FLAG, "enabled": FLAG, "reason": MAYBE_TEXT,
                           "disabled_by": {"enum": ["operator", "parent", "workspace", "workflow", None], "description": "The widest file that disables it"},
                           "locked_by": {"enum": ["operator", "parent", None], "description": "A workflow cannot enable it"},
                           "scopes": {"type": "object", "additionalProperties": record({"enabled": FLAG, "fixed": MAYBE_TEXT})}}),
    "Guard": record({"path": TEXT, "workflow": TEXT, "problem": MAYBE_TEXT, "plugins": items(ref("PluginState")), "guardrails": record({
        "packs": items(record({"ref": TEXT, "scope": TEXT, "local": FLAG})), "available_packs": items(TEXT),
        "webhook": {"oneOf": [record({"enabled": FLAG, "name": TEXT, "secret_ref": MAYBE_TEXT}), {"type": "null"}]},
        "operator": record({"proxy": MAYBE_TEXT | {"description": "Host and port only"}, "require_strict_outputs": FLAG, "isolated": FLAG})})}),
    "Workspace": record({"name": TEXT, "default": FLAG, "halted": FLAG}),
    "Session": record({"session_id": TEXT, "user": TEXT, "roles": items(TEXT), "label": TEXT, "kind": {"enum": ["remote_cli", "browser"]}, "issued_at": NUMBER, "expires_at": NUMBER,
                       "last_seen_at": NUMBER, "revoked_at": MAYBE_NUMBER, "revoked_by": MAYBE_TEXT, "current": FLAG | {"description": "The session of this request"}}),
    "Lease": record({"session_id": TEXT, "user": TEXT, "roles": items(TEXT), "label": TEXT, "kind": {"enum": ["remote_cli", "browser"]}, "issued_at": NUMBER, "expires_at": NUMBER,
                       "last_seen_at": NUMBER, "revoked_at": MAYBE_NUMBER, "revoked_by": MAYBE_TEXT, "current": FLAG | {"description": "The session of this request"}} | {"token": TEXT | {"description": "The bearer token of the lease. Only this answer has it"}}),
    "Panel": record({"name": TEXT, "title": TEXT, "actions": items(TEXT)})}
RUN_BODY = record({"path": TEXT}, vars={"type": "object"}, dry_run=FLAG | {"default": False, "description": "Send nothing, and use a temporary journal"},
                  fixtures={"type": "object", "description": "Answers for a dry run. See 'unop docs cli'"})
NO_BODY: Schema = {"type": "object"}

# The addresses that a workspace has in the daemon, and in the hub below /api/nodes/{node}.
SHARED: dict[str, Schema] = {
    "GET /workflows": op("The workflows of the workspace. No file is executed", items(ref("Workflow"))),
    "GET /workflows/plan": op("The plan of 'unop check'", ref("Plan"), query={"path!": TEXT}, errors=(409, 429)),
    "GET /connections": op("The connections and the packs that the workflows name. It has the names of secrets, never a value", ref("Connections")),
    "GET /audit": op("The newest 100 decisions, directives, and stops, with the person who sent them", items(ref("Audit"))),
    "GET /status": op("True after kill-all, until rearm", record({"halted": FLAG})),
    "GET /runs/{run_id}": op("One run with its steps, calls, approvals, and directives", ref("RunDetail")),
    "GET /runs/{run_id}/events": op("The newest 500 events of the run", items(ref("Event"))),
    "POST /runs": op("Start a run (202), or do a dry run to its end (200)", ref("Started"), 202, body=RUN_BODY, more={200: ref("DryRun")}, errors=(404, 429)),
    "POST /runs/{run_id}/resume": op("Continue a run", ref("Started"), 202, body=NO_BODY, errors=(429,)),
    "POST /runs/{run_id}/settle": op("Say if calls with an unknown effect had their effect in the target system. Then the run continues", ref("Started"), 202,
                                     body=record({"calls": {"type": "object", "additionalProperties": {"enum": ["applied", "failed"]}, "description": "CALL_ID: applied or failed"}}), errors=(400, 409, 429)),
    "POST /runs/{run_id}/rollback": op("Undo the applied calls of a run", ref("Started"), 202, body=NO_BODY, errors=(429,)),
    "POST /runs/{run_id}/kill": op("Stop a run", record({"run_id": TEXT}, message=TEXT, state=TEXT, error=TEXT), 202, body=NO_BODY, errors=(409, 429)),
    "POST /runs/{run_id}/pause": op("Pause a run before its next step", record({"run_id": TEXT, "message": TEXT}), 202, body=NO_BODY, errors=(409, 429)),
    "POST /runs/{run_id}/replay": op("Compare the saved result with the code of now", record(
        {"run_id": TEXT, "result": {"enum": ["HIT", "STALE"]}, "component": MAYBE_TEXT}), body=NO_BODY, errors=(409, 429)),
    "POST /runs/{run_id}/fork": op("Start a new run from a step of this run", ref("Started"), 202, body=record({"from": TEXT}), errors=(429,)),
    "POST /runs/{run_id}/steer": op("Give a text to the next agent call of the run", record({"run_id": TEXT}), 202, body=record({"message": TEXT}), errors=(409, 429)),
    "POST /approvals/{approval_id}": op("Record a decision. After the last open one, the run continues", ref("Started"), 202, body=record({"grant": FLAG}), errors=(409, 429)),
    "POST /kill-all": op("Stop all runs of the workspace, and block new ones", record({"message": TEXT}), body=NO_BODY, errors=(409, 429)),
    "POST /rearm": op("Permit new runs again", record({"message": TEXT}), body=NO_BODY, errors=(409, 429))}

REVOKED = record({"revoked": COUNT | {"description": "The number of sessions that this request ended"}})
# The sessions, which both servers have.
SESSIONS: dict[str, Schema] = {
    "GET /api/sessions": op("Your sessions, newest first. An admin gets the sessions of all users. A session that ended stays in the list for 30 days", items(ref("Session")), errors=(404, 503)),
    "POST /api/sessions": op("Make a lease for a laptop. It ends at expires_at, or at once after a revocation. A lease cannot make a lease", ref("Lease"), 201, body=record(
        {"label": TEXT | {"minLength": 1, "maxLength": 64}}, ttl_s=COUNT | {"default": 28800, "minimum": 60, "description": "Seconds. The maximum is session_max_s of the operator"}), errors=(404, 503)),
    "DELETE /api/sessions/{session_id}": op("End one session, and the leases that it made. An admin can end the sessions of all users", REVOKED, errors=(503,)),
    "POST /api/sessions/revoke-user/{username}": op("End each session of a user. Only for an admin", REVOKED, body=NO_BODY, errors=(503,)),
    "POST /api/sessions/revoke-all": op("End each session of all users, also this one. Tokens stay valid. Only for an admin", REVOKED, body=NO_BODY, errors=(404, 503))}

# The addresses of the page, which both servers have.
PAGE: dict[str, Schema] = SESSIONS | {
    "GET /": op("The web page", TEXT, media="text/html", public=True),
    "GET /login": op("The sign-in page", TEXT, media="text/html", public=True),
    "GET /{file}": op("A file of the page. A file below ui/plugins/ needs the token. A file below ui/vendor/ is from the directory vendor/ of ui_dir", ANY, media="*/*", public=True),
    "POST /login": op("Exchange the token for a cookie. It needs an Origin header", record({"ok": FLAG}), body=record({"token": TEXT}),
                      headers={"Origin!": TEXT}, public=True, errors=(401, 503)),
    "POST /logout": op("End the session of this browser on the server, and delete its cookie. It needs an Origin header", record({"ok": FLAG}), body=NO_BODY, headers={"Origin!": TEXT}, public=True, errors=(503,)),
    "GET /login/options": op("sso is true if the server has a sign-in with an identity provider. users is true if each person has an own token", record({"sso": FLAG, "users": FLAG}), public=True),
    "GET /login/start": op("Go to the identity provider", TEXT, 303, media="text/plain", public=True, errors=(404, 503)),
    "GET /login/callback": op("The return from the identity provider. It sets the cookie", TEXT, 303, media="text/plain", public=True, errors=(401, 403, 404, 503),
                              query={"code": TEXT, "state!": TEXT, "error": TEXT}),
    "GET /metrics": op("Numbers for Prometheus, in its text format 0.0.4. It needs the token of the server, of a user, or of metrics_token_ref", TEXT, media="text/plain"),
    "GET /api/openapi.json": op("This document", {"type": "object"})}


def ui(**more: Schema) -> Schema:
    """GET /api/ui. user is absent on a server without users."""
    return op("The panels of the operator, and the signed-in user with the actions of this user",
              record({"panels": items(ref("Panel")), "sign_out": FLAG, "sessions": FLAG | {"description": "The server keeps a list of sessions"}}, user=record({"name": TEXT, "can": items(TEXT)}), **more))


def below(prefix: str, table: Mapping[str, Schema]) -> dict[str, Schema]:
    """The same operations at /<prefix>/..."""
    return {key.replace(" ", f" {prefix}", 1): value for key, value in table.items()}


def document(title: str, description: str, cookie: str, table: Mapping[str, Schema], schemas: Mapping[str, Schema] = {}) -> dict[str, Any]:
    paths: dict[str, Any] = {}
    for key, value in table.items():
        method, path = key.split(" ", 1)
        names = re.findall(r"{(\w+)}", path)
        codes = {421, *value["errors"], *(() if value["public"] else (401, 403)), *((404,) if names else ()), *((400, 403, 411, 413) if method == "POST" else ())}
        responses = value["responses"] | {str(code): {"description": REASONS[code], "content": {"application/json": {"schema": ref("Error")}}}
                                          for code in sorted(codes) if str(code) not in value["responses"]}
        paths.setdefault(path, {})[method.lower()] = {
            "operationId": method.lower() + "".join(f"_{part}" for part in re.findall(r"\w+", path)) if path != "/" else "get_page",
            "summary": value["summary"], "responses": responses,
            "parameters": [{"name": name, "in": "path", "required": True, "schema": TEXT} for name in names] + value["parameters"],
            **({"requestBody": value["requestBody"]} if "requestBody" in value else {}), **({"security": []} if value["public"] else {})}
    return {"openapi": "3.1.0", "info": {"title": title, "version": "1", "description": description}, "paths": paths,
            "security": [{"token": []}, {"cookie": []}],
            "components": {"schemas": SCHEMAS | dict(schemas), "securitySchemes": {
                "token": {"type": "http", "scheme": "bearer"},
                "cookie": {"type": "apiKey", "in": "cookie", "name": cookie,
                           "description": "POST /login sets it. PORT is the port of the server. A POST with a cookie needs an Origin header"}}}}
