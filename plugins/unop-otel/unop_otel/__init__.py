"""Send one OpenTelemetry trace for each run, as OTLP/HTTP with JSON. It uses the standard library only."""

import asyncio
import hashlib
import http.client
import ipaddress
import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from unop import storage
from unop.contracts import Json
from unop.journal import Journal

RUNTIME = Path(".runtime")
FINAL = {"run.SUCCEEDED", "run.FAILED", "run.ROLLED_BACK", "run.ROLLBACK_FAILED"}
BAD = {"FAILED", "FAILED_CLEAN", "FAILED_DIRTY", "ROLLBACK_FAILED", "UNDO_FAILED", "UNKNOWN", "DENIED"}
ENDED = {"SUCCEEDED", "FAILED_CLEAN", "FAILED_DIRTY", "APPLIED", "FAILED", "DENIED", "CANCELLED", "UNKNOWN", "UNDONE", "UNDO_FAILED"}
OK, ERROR = 1, 2
INTERNAL, CLIENT = 1, 3


class OtelSink:
    """endpoint: the address before /v1/traces. headers: a value env://NAME comes from the variable NAME.

    A secret goes over https, or over http to this computer. allow_insecure_http: only for a network that you trust.
    The default is the standard variable OTEL_EXPORTER_OTLP_ENDPOINT, or http://127.0.0.1:4318.
    """

    def __init__(self, *, endpoint: str = "", headers: Mapping[str, str] = {}, service: str = "unop", timeout_s: float = 10,
                 allow_insecure_http: bool = False) -> None:
        self._url = urlsplit((endpoint or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")).rstrip("/") + "/v1/traces")
        if self._url.scheme not in ("http", "https") or not self._url.hostname or self._url.username or self._url.query:
            raise ValueError("endpoint must be an http or https URL without credentials or a query")
        if (self._url.scheme == "http" and any(value.startswith("env://") for value in headers.values())
                and not allow_insecure_http and not _loopback(self._url.hostname)):
            raise ValueError("a secret header needs an https endpoint. For your own network, the operator can set allow_insecure_http = true"
                             " in [plugins.otel] of policy.toml")
        self._headers = {name: _value(value) for name, value in headers.items()}
        self._service, self._timeout_s = service, timeout_s

    async def emit(self, seq: int, event_type: str, payload: Mapping[str, Json]) -> None:
        if event_type in FINAL:
            await asyncio.to_thread(self._send, str(payload["run_id"]), seq)

    def _send(self, run_id: str, seq: int) -> None:
        journal = storage.journal(RUNTIME)
        try:
            found = spans(journal, run_id, seq)
        finally:
            journal.close()
        body = {"resourceSpans": [{"resource": {"attributes": _attributes({"service.name": self._service})},
                                   "scopeSpans": [{"scope": {"name": "unop"}, "spans": found}]}]}
        connect = http.client.HTTPSConnection if self._url.scheme == "https" else http.client.HTTPConnection
        connection = connect(self._url.hostname or "", self._url.port, timeout=self._timeout_s)
        try:
            connection.request("POST", self._url.path, json.dumps(body).encode(), {"Content-Type": "application/json"} | self._headers)
            status = connection.getresponse().status
        finally:
            connection.close()
        if status != 200:
            raise RuntimeError(f"the collector sent status {status}")


def _loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def _value(value: str) -> str:
    if not value.startswith("env://"):
        return value
    if not (found := os.environ.get(value.removeprefix("env://"), "")):
        raise ValueError(f"the environment variable {value.removeprefix('env://')} is not set")
    return found


def trace_id(run_id: str) -> str:
    """The same for each process that continues the run."""
    return hashlib.sha256(f"trace:{run_id}".encode()).hexdigest()[:32]


def _span_id(name: str) -> str:
    return hashlib.sha256(f"span:{name}".encode()).hexdigest()[:16]


def _attributes(values: Mapping[str, Any]) -> list[Json]:
    return [{"key": key, "value": {"boolValue": value} if isinstance(value, bool) else {"intValue": str(value)} if isinstance(value, int)
             else {"stringValue": str(value)}} for key, value in values.items() if value is not None]


def _span(trace: str, own: str, parent: str | None, name: str, kind: int, start: float, end: float, state: str, attributes: Mapping[str, Any],
          events: Sequence[tuple[str, float]] = ()) -> dict[str, Json]:
    span: dict[str, Json] = {
        "traceId": trace, "spanId": _span_id(own), "name": name, "kind": kind, "startTimeUnixNano": str(int(start * 1e9)), "endTimeUnixNano": str(int(end * 1e9)),
        "attributes": _attributes({"unop.state": state, **attributes}), "status": {"code": ERROR if state in BAD else OK},
        "events": [{"name": text, "timeUnixNano": str(int(at * 1e9))} for text, at in events]}
    return span | ({"parentSpanId": _span_id(parent)} if parent else {})


def spans(journal: Journal, run_id: str, seq: int) -> list[Json]:
    """The spans of a run and its subflows up to the event seq. After a rollback, only the spans of the rollback."""
    found: list[Json] = []
    read = journal.connection.execute
    names = read("WITH RECURSIVE tree (id) AS (VALUES (?) UNION SELECT r.run_id FROM runs r JOIN tree ON r.parent_run_id = tree.id)"
                 " SELECT r.* FROM runs r JOIN tree ON r.run_id = tree.id", (run_id,)).fetchall()
    marks = ", ".join("?" * len(FINAL))
    before = read(f"SELECT max(seq) AS seq FROM events WHERE run_id = ? AND seq < ? AND type IN ({marks})", (run_id, seq, *FINAL)).fetchone()["seq"]
    trace = trace_id(run_id)
    for run in names:
        events = [(row["seq"], row["type"], json.loads(row["payload"]), row["at"]) for row in read(
            "SELECT * FROM events WHERE run_id = ? AND seq > ? AND seq <= ? ORDER BY seq", (run["run_id"], before or 0, seq))]
        if not events:
            continue
        root = f"rollback:{run['run_id']}:{seq}" if before else run["run_id"]
        parent = run["run_id"] if before else run["parent_run_id"] if run["run_id"] != run_id else None
        states = [type.partition(".")[2] for _, type, _, _ in events if type.startswith("run.") and type != "run.acquired"]
        notes = [(type, at) for _, type, _, at in events if type.startswith(("approval.", "control.", "steer.")) or type in ("run.WAITING_APPROVAL", "run.PAUSED")]
        found.append(_span(trace, root, parent, ("rollback " if before else "run ") + run["workflow_id"], INTERNAL, events[0][3], events[-1][3],
                           states[-1] if states else run["state"], {"unop.run_id": run["run_id"], "unop.workflow": run["workflow_id"]}, notes))
        attempts = {row["attempt_id"]: row for row in read("SELECT * FROM step_attempts WHERE run_id = ?", (run["run_id"],))}
        calls = {row["call_id"]: row for row in read("SELECT c.* FROM tool_calls c JOIN step_attempts a USING (attempt_id) WHERE a.run_id = ?", (run["run_id"],))}
        times: dict[tuple[str, str], list[tuple[str, float]]] = {}
        for _, type, payload, at in events:
            kind, _, state = type.partition(".")
            if kind in ("attempt", "call") and kind in payload:
                times.setdefault((kind, payload[kind]), []).append((state, at))
        for (kind, id), changes in times.items():
            state, end = changes[-1]
            if state not in ENDED:
                continue
            suffix = f":{seq}" if before else ""
            if kind == "attempt":
                row = attempts[id]
                found.append(_span(trace, id + suffix, root, f"step {row['step_id']}", INTERNAL, changes[0][1], end, state,
                                   {"unop.step": row["step_id"], "unop.attempt": row["attempt_no"]}))
                continue
            row, request = calls[id], json.loads(journal.unpack(dict(calls[id]))["request"])
            start = next((at for name, at in changes if name in ("DISPATCHED", "UNDOING")), changes[0][1])  # not the wait for a person
            target = str(request["target"]).partition("?")[0]
            facts = {"unop.connection": request["connection"], "unop.op": request["op"], "unop.target": target, "unop.risk": row["risk"]}
            if request["connection"] == "agent":
                facts |= {"gen_ai.operation.name": "chat", "gen_ai.request.model": target.partition(":")[2]}
            above = row["attempt_id"] + suffix if ("attempt", row["attempt_id"]) in times else root
            waits = [(name, at) for name, at in changes if name in ("WAITING_APPROVAL", "UNKNOWN")]
            found.append(_span(trace, id + suffix, above, f"{request['op']} {request['connection']}", CLIENT, start, end, state, facts, waits))
    return found
