"""A2A ConnectionDriver for the protocol version 0.1: agent.json, tasks/send, tasks/get, and tasks/cancel. All traffic goes through HttpDriver."""

import asyncio
import hashlib
import json
import re
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from unop.contracts import BlockedRequest, Json, Request, Response, Risk
from unop.defaults.http import HttpDriver
from unop.policy import origin

CARD = ".well-known/agent.json"
OPS: Mapping[str, set[str]] = {"DISCOVER": set(), "GET": {"id", "historyLength", "wait_s"},
                               "SEND": {"message", "sessionId", "historyLength", "metadata"}, "CANCEL": {"id"}}
TYPES: Mapping[str, type] = {"id": str, "sessionId": str, "historyLength": int, "wait_s": int, "metadata": dict, "message": dict}
TARGET = re.compile(r"(https?://[A-Za-z0-9.-]+(?::\d{1,5})?)/+([A-Za-z0-9._~/-]*)")
ACTIVE = ("submitted", "working")
STATES = (*ACTIVE, "input-required", "completed", "canceled", "failed", "unknown")
NOT_FOUND, NOT_CANCELABLE, NO_METHOD = -32001, -32002, -32601
REFUSED = {-32700, -32600, NO_METHOD, -32602, NOT_FOUND, NOT_CANCELABLE, -32003, -32004}  # with these answers the server did nothing
MAX_MESSAGE = 1024 * 1024
MAX_ID = 256
POLL_S = 1.0


class A2ADriver:
    """The target is the address of the agent: base_url and a path. The secret goes only to the origin of base_url.

    allow_insecure_*: unop reads these keys only from an operator file.
    """

    idempotent = True  # the task ID comes from the external key, and SEND looks for that task before it sends
    operations = tuple(OPS)

    def __init__(self, *, allow_insecure_private_network: bool = False, allow_insecure_http: bool = False) -> None:
        self._http = HttpDriver(allow_private_network=allow_insecure_private_network, allow_insecure_http=allow_insecure_http)

    def canonicalize(self, raw: Request) -> Request:
        where, op, args = f"{raw.connection}:", raw.op.upper(), dict(raw.args)
        if op not in OPS:
            raise BlockedRequest(f"{where} the operations are {', '.join(OPS)}")
        match = TARGET.fullmatch(raw.target)
        if match is None or any(part in (".", "..") for part in match[2].split("/")) or "//" in match[2]:
            raise BlockedRequest(f"{where} base_url must be an http or https origin, and the path can have letters, digits, and . _ ~ / -")
        if (op == "DISCOVER") != (f"/{match[2]}".endswith(f"/{CARD}")):
            raise BlockedRequest(f"{where} DISCOVER needs the path {CARD}. Each other operation needs the path of the url in the agent card")
        if unknown := args.keys() - OPS[op]:
            raise BlockedRequest(f"{where} {op} does not take {', '.join(sorted(unknown))}")
        if args.get("message") and isinstance(args["message"], str):
            args["message"] = {"role": "user", "parts": [{"type": "text", "text": args["message"]}]}
        for name, value in args.items():
            if type(value) is not TYPES[name] or (isinstance(value, int) and value < 0) or (isinstance(value, str) and not 0 < len(value) <= MAX_ID):
                raise BlockedRequest(f"{where} {name} is not valid")
        if missing := {"SEND": {"message"}, "GET": {"id"}, "CANCEL": {"id"}}.get(op, set()) - args.keys():
            raise BlockedRequest(f"{where} {op} needs {', '.join(missing)}")
        if len(json.dumps(args)) > MAX_MESSAGE:
            raise BlockedRequest(f"{where} the request has more than {MAX_MESSAGE} bytes")
        return raw._replace(op=op, target=f"{match[1]}/{match[2]}", args=args)

    def classify(self, req: Request) -> Risk:
        return "read" if req.op.upper() in ("DISCOVER", "GET") else "mutate"

    async def send(self, req: Request, secret: str | None, external_key: str, timeout_s: float) -> Response:
        async def call(method: str, params: Mapping[str, Json]) -> tuple[Response, int | None]:
            body: Json = {"jsonrpc": "2.0", "id": external_key, "method": method, "params": dict(params)}
            reply = await self._http.send(Request(req.connection, "POST", req.target, {"json": body}), secret, external_key, timeout_s)
            return _task(reply, external_key, params["id"])

        args: dict[str, Any] = dict(req.args)
        if req.op == "DISCOVER":
            return _card(req, await self._http.send(Request(req.connection, "GET", req.target, {}), secret, external_key, timeout_s))
        if req.op == "GET":
            deadline = time.monotonic() + min(args.pop("wait_s", 0), timeout_s)
            while True:
                reply, _ = await call("tasks/get", args)
                if reply.effect != "applied" or _state(reply) not in ACTIVE or (left := deadline - time.monotonic()) <= 0:
                    return reply
                await asyncio.sleep(min(POLL_S, left))
        if req.op == "SEND":
            args["id"] = "unop-" + hashlib.sha256(external_key.encode()).hexdigest()[:40]
            found, code = await call("tasks/get", {"id": args["id"]})
            if code != NOT_FOUND:  # an earlier SEND of this call can have started the task. Without a clear answer, nobody knows
                return found if found.effect == "applied" or code == NO_METHOD else found._replace(effect="unknown")
            return (await call("tasks/send", args))[0]
        reply, code = await call("tasks/cancel", args)
        if code == NOT_CANCELABLE:  # an earlier CANCEL of this call can have had its effect
            now, _ = await call("tasks/get", args)
            if now.effect == "applied" and _state(now) == "canceled":
                return now
        return reply


def _card(req: Request, reply: Response) -> Response:
    if reply.effect != "applied" or not isinstance(reply.body, dict):
        return Response("", "none", None, f"no agent card. HTTP status {reply.status}: {str(reply.body)[:300]}")
    url = reply.body.get("url")
    try:
        same = isinstance(url, str) and origin(url) == origin(req.target)
    except ValueError:
        same = False
    if not same:
        raise BlockedRequest(f"{req.connection}: the url in the agent card has a different origin than {urlsplit(req.target).netloc}: {str(url)[:200]!r}")
    return reply


def _task(reply: Response, key: str, task_id: Json) -> tuple[Response, int | None]:
    """The task in a JSON-RPC answer, or the error and its code. status is None for an error: the call then fails."""
    body: Any = reply.body
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict) and type(error.get("code")) is int and body.get("id") in (key, None):
        code: int = error["code"]
        return Response("", "none" if code in REFUSED else "unknown", None, f"A2A error {code}: {str(error.get('message'))[:500]}"), code
    if reply.effect != "applied":
        return Response("", reply.effect, None, f"HTTP status {reply.status}: {str(body)[:500]}"), None
    task = body.get("result") if isinstance(body, dict) and body.get("id") == key else None
    if (isinstance(task, dict) and task.get("id") == task_id and isinstance(task.get("status"), dict) and task["status"].get("state") in STATES):
        return reply._replace(body=task), None
    return Response("", "unknown", None, "the answer is not a task of A2A 0.1"), None


def _state(reply: Response) -> str:
    task: Any = reply.body
    return str(task["status"]["state"])
