"""Compare the journal with the hash chain of its events. This finds a changed, deleted, or moved row.

shortcut: the chain has no key. A person who can write the journal can compute a new chain. unop-sign gives a signature outside the journal.
"""

import base64
import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

from .contracts import Json
from .blobs import BlobError
from .journal import PLACE, Journal, effect_digest, event_hash, place_digest
from .manifest import digest
from .retention import record

# The states that an approval can have after its last event. None: nobody decided.
DECIDED: Mapping[str | None, tuple[str, ...]] = {None: ("PENDING", "EXPIRED"), "GRANTED": ("GRANTED", "CONSUMED", "EXPIRED"), "DENIED": ("DENIED",)}


class LogError(Exception):
    """The journal does not agree with its events."""


def _moved(table: str, row: Mapping[str, Any], seen: Mapping[str, Any]) -> bool:
    """An older version of unop wrote no place_digest."""
    return "place_digest" in seen and place_digest(table, row) != seen["place_digest"]


def lost(journal: Journal) -> list[str]:
    """The runs that have events, and no row."""
    return [row["run_id"] for row in journal.connection.execute("SELECT DISTINCT run_id FROM events WHERE run_id NOT IN (SELECT run_id FROM runs) ORDER BY run_id")]


def _events(value: Mapping[str, Any]) -> list[dict[str, Json]]:
    return [{name: json.loads(row[name]) if name == "payload" else row[name] for name in ("type", "payload", "at", "prev_hash", "row_hash")} for row in value["events"]]


def check_chain(run_id: str, events: Sequence[Mapping[str, Any]]) -> str:
    """Return the last hash. Raise LogError at the first event that does not agree."""
    previous = ""
    for number, event in enumerate(events, 1):
        if event["row_hash"] is None:
            raise LogError(f"event {number} has no hash. An older version of unop wrote it")
        actual = event_hash(previous, run_id, event["type"], json.dumps(event["payload"]), event["at"])
        if event["prev_hash"] != previous or event["row_hash"] != actual:
            raise LogError(f"event {number} ({event['type']}) was changed, or an event before it is missing")
        previous = actual
    if not previous:
        raise LogError(f"run {run_id} has no events")
    return previous


def check_journal(journal: Journal, run_id: str) -> list[dict[str, Json]]:
    """Compare the rows of a run with the digests in its events. Return the events."""
    try:
        value = record(journal, run_id)
    except BlobError as error:
        raise LogError(str(error)) from error
    check_record(value)
    return _events(value)


def check_record(value: Mapping[str, Any]) -> str:
    """Compare the rows of a run, or one line of an archive, with the digests in its events. Return the last hash."""
    events = _events(value)
    head = check_chain(value["run"]["run_id"], events)
    check_rows(value["run"], value["attempts"], value["calls"], value["approvals"], events)
    return head


def check_rows(stored: Mapping[str, Any], stored_attempts: Sequence[Mapping[str, Any]], stored_calls: Sequence[Mapping[str, Any]], stored_approvals: Sequence[Mapping[str, Any]], events: Sequence[Mapping[str, Any]]) -> None:
    calls: dict[str, dict[str, Any]] = {}
    approvals: dict[str, dict[str, Any]] = {}
    attempts: dict[str, dict[str, Any]] = {}
    run: dict[str, Any] = {}
    for event in events:
        payload: Any = event["payload"]
        kind = str(event["type"]).partition(".")[0]
        target = calls.setdefault(payload["call"], {}) if kind == "call" else attempts.setdefault(payload["attempt"], {}) if kind == "attempt" else approvals.setdefault(payload["approval"], {}) if payload.get("approval") else run
        state = str(event["type"]).partition(".")[2]  # run.steer, run.acquired and control.kill are not states: a state has capitals
        target |= payload | ({"state": state} if kind in ("run", "attempt", "call", "approval") and state.isupper() else {})
    rows = {row["call_id"]: row for row in stored_calls}
    if rows.keys() != calls.keys():
        raise LogError(f"the journal has {len(rows)} calls, and the events have {len(calls)}")
    for call_id, row in rows.items():
        seen = calls[call_id]
        if row["state"] != seen["state"]:
            raise LogError(f"the state of call {call_id} was changed")
        if digest("request", json.loads(row["request"])) != seen.get("request_digest") or row["request_digest"] != seen.get("request_digest"):
            raise LogError(f"the request of call {call_id} was changed")
        if (digest("response", json.loads(row["response"])) if row["response"] else None) != seen.get("response_digest"):
            raise LogError(f"the response of call {call_id} was changed")
        if _moved("tool_calls", row, seen):
            raise LogError(f"the place of call {call_id} was changed: {' or '.join(PLACE['tool_calls'])}")
        if ("effect_digest" in seen and effect_digest(row) != seen["effect_digest"] or row["applied_seq"] != seen.get("applied_seq", row["applied_seq"])
                or "effect_digest" in seen and (digest("undo", json.loads(row["undo_data"])) if row["undo_data"] else None) != seen.get("undo_digest")):
            raise LogError(f"the key or the undo of call {call_id} was changed")
    steps = {row["attempt_id"]: row for row in stored_attempts}
    if steps.keys() != attempts.keys():
        raise LogError(f"the journal has {len(steps)} step attempts, and the events have {len(attempts)}")
    for attempt_id, row in steps.items():
        seen = attempts[attempt_id]
        if _moved("step_attempts", row, seen):
            raise LogError(f"the name or the number of step {row['step_id']} was changed")
        if "place_digest" in seen and ((digest("trace", row["trace"]) if row["trace"] else None) != seen.get("trace_digest") or row["continuation_digest"] != seen.get("continuation_digest")
                                       or row["continuation"] and hashlib.sha256(base64.b64decode(row["continuation"])).hexdigest() != row["continuation_digest"]):
            raise LogError(f"the trace or the continuation of step {row['step_id']} was changed")
        if row["state"] != seen["state"] or "output_digest" in seen and (digest("output", json.loads(row["output"])) if row["output"] else None) != seen["output_digest"]:
            raise LogError(f"the state or the output of step {row['step_id']} was changed")
    decisions = {row["approval_id"]: row for row in stored_approvals}
    for approval_id in approvals | decisions:
        seen, row = approvals.get(approval_id, {}), decisions.get(approval_id, {})
        asked = calls.get(str(row.get("call_id")), {})  # without a decision, only the event of the call has the digest and the time
        if (row.get("state") not in DECIDED[seen.get("state")] or row.get("actor") != seen.get("actor")
                or any(row.get("action_digest") != proof.get("action_digest") for proof in ([asked, seen] if seen else [asked]))
                or row.get("expires_at") != asked.get("expires_at", row.get("expires_at"))):
            raise LogError(f"approval {approval_id} was changed")
    if missing := {call_id for call_id, seen in calls.items() if "action_digest" in seen} - {row["call_id"] for row in decisions.values()}:
        raise LogError(f"the approval of call {min(missing)} is missing")
    if stored["state"] != run["state"] or _moved("runs", stored, run) or stored["parent_run_id"] != run.get("parent") or any(stored[key] != run.get(key) for key in ("code_digest", "manifest_digest")):
        raise LogError("the row of the run was changed")
    if "input_digest" in run and digest("input", json.loads(stored["input"])) != run["input_digest"]:
        raise LogError("the input of the run was changed")
    if (digest("output", json.loads(stored["output"])) if stored["output"] else None) != run.get("output_digest"):
        raise LogError("the output of the run was changed")
