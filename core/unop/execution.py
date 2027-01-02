"""Execution of one step attempt: the call state machine, agent calls, and suspension.

A resumed step runs again from its start. Each call finds its journal row by ordinal and must have the same
request digest. A completed call returns its journaled response. Thus a call applies at most once.
"""

import asyncio
import base64
import contextlib
import hashlib
import inspect
import json
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any, get_type_hints

from pydantic import ConfigDict, TypeAdapter, ValidationError, create_model

from . import hooks, plugins, policy, system
from .contracts import (Action, AgentRequest, AgentSuspended, BlockedRequest, CallState, FolderError, Json, Request, Response, Risk,
                        RunnerSpec, Scope, ToolCall, ToolSpec)
from .ballot import open_ballot
from .defaults.approval import BALLOT, IN_FLOW
from .defaults.mock_runner import MockAgentRunner
from .defaults.secrets import MARK
from .folder import catalog, rules_for
from .journal import Row
from .manifest import digest
from .plugins import PluginError

if TYPE_CHECKING:
    from .runtime import Engine, Gate

KILL_GRACE_S = 3.0
MAX_REASON = 1000  # characters of the text that ctx.approve shows

type Send = Callable[[str, str], Awaitable[Response]]  # (call_id, external_key)


class Refused(Exception):
    """Policy or a person refused the action. The step does not retry."""


class CallFailed(Exception):
    """The evidence shows that the call had no effect."""


class CallUnknown(Exception):
    """The call was sent and its effect is not known."""


class Diverged(Exception):
    """Verify replay: the code made a different request."""


class Suspend(BaseException):
    """A decision is necessary. BaseException: user code must not catch it by accident."""


def external_key(run_id: str, step_key: str, ordinal: int, generation: int) -> str:
    """H("ext", [arguments in order])."""
    return digest("ext", [run_id, step_key, ordinal, generation])


def dump(value: Any, type_: Any = Any) -> Json:
    result: Json = TypeAdapter(type_).dump_python(value, mode="json")
    return result


CHANGING_TOOL: ContextVar[bool] = ContextVar("CHANGING_TOOL", default=False)
NO_REPEAT = "the effect is not known, and unop cannot repeat the call"


class ToolCallContext:
    def __init__(self, call_id: str) -> None:
        self.call_id = call_id
        self.undo_data: tuple[Json] | None = None

    def record_undo(self, data: Json) -> None:
        self.undo_data = (data,)


class StepRun:
    """StepContext for one attempt. With undoing=True it executes an undo handler."""

    def __init__(self, engine: "Engine", attempt: Row, layers: Sequence[policy.Layer], *, undoing: bool = False) -> None:
        self.engine = engine
        self.attempt = attempt
        self.layers = layers
        self.limits = policy.limits(layers)
        self.undoing = undoing
        self.approved = False  # of an undo: somebody approved the call that it undoes, and saw the name of the handler
        self.run_id = engine.run_id
        self.vars: Mapping[str, Json] = engine.vars
        self.config: Mapping[str, Json] = engine.config
        self.agent = Agent(self)
        self.trace: dict[str, str] = dict(json.loads(attempt["trace"] or "[]"))
        self.rows: dict[int, Row] = {row["ordinal"]: row for row in engine.journal.calls(attempt["attempt_id"])}
        self.stale = {row["call_id"] for row in self.rows.values() if row["state"] == "UNKNOWN"}
        self.next_ordinal = 0
        self.closed: BaseException | None = None  # admission is closed
        self.refusal: Refused | None = None
        self._doomed: set[str] = set()
        self._serial = asyncio.Lock()  # mutations have concurrency 1
        self._inflight: set[asyncio.Task[Response]] = set()
        self._clock = 0
        self.files: list[str] = []  # files that this execution read

    # StepContext.

    async def request(self, connection: str, op: str, path: str, *, undo: str | None = None,
                      irreversible: bool = False, **args: Json) -> Response:
        if connection == IN_FLOW:
            raise Refused(f"a connection cannot have the name {IN_FLOW}")
        table: Any = self.engine.manifest.data.get("connections") or {}
        config = table.get(connection)
        if config is None:
            raise Refused(f"the manifest has no connection {connection}")
        driver = self.engine.driver(connection)
        raw = Request(connection, op, policy.target(config, path), args, config.get("secret_ref"))
        try:
            request = driver.canonicalize(raw)._replace(connection=connection, secret_ref=raw.secret_ref)
        except BlockedRequest as error:
            self.engine.emit(self, "BLOCKED", f"{op} {path}: {error}")
            raise Refused(str(error)) from error
        risk = plugins.risk(driver, request, bool(undo or irreversible))

        def prepare() -> Send:
            secret = self.engine.login(driver, request)
            return lambda call_id, key: driver.send(request, secret, key, self.limits["request_timeout_s"])

        return await self.call(self.ordinal(), request, risk, policy.decide(self.layers, request, risk), prepare,
                               undo=undo, irreversible=irreversible)

    async def approve(self, reason: str, *, driver: str | None = None) -> bool:
        """Ask the operator. True: granted. False: denied or expired, also after a resume, in a replay, and for a retry of the step.

        A grant permits no request. The gates of the operator decide, and then also 'driver'.
        """
        if self.undoing:
            raise Refused("an undo handler cannot use ctx.approve: an undo must not wait for a person")
        if not isinstance(reason, str) or not 0 < len(reason) <= MAX_REASON:
            raise ValueError(f"the reason of ctx.approve must have 1 to {MAX_REASON} characters")
        step = self.attempt["step_id"]
        request = Request(IN_FLOW, "APPROVE", step, {"reason": reason} | ({} if driver is None else {"driver": driver}))
        what = f"APPROVE {step}: {json.dumps(reason)}"
        row = self.plan(self.ordinal(), request, "read", undo=None, irreversible=False)
        if row["state"] in ("APPLIED", "DENIED"):
            self.engine.emit(self, "CACHED", f"{what}: {'granted' if row['state'] == 'APPLIED' else 'denied'}")
            return bool(row["state"] == "APPLIED")
        if row["state"] == "CANCELLED" or self.engine.verify:
            raise self._refuse(f"{what}: {row['state']}")
        async with self._serial:
            self._admit(row, what)
            if row["state"] == "PLANNED" and self.engine.journal.denied(self.run_id, self.attempt["step_key"], row["ordinal"], row["request_digest"]):
                self._set(row, "DENIED")
                self.engine.emit(self, "DENIED", f"{what}: an earlier attempt got the denial")
                return False
            try:
                extra = self.engine.added_gate(driver)
            except PluginError as error:
                raise Refused(str(error)) from error
            if await self._decide(row, request, extra):
                return False
            response = Response(row["call_id"], "applied", None, True)
            self._set(row, "APPLIED", response=json.dumps(response._asdict()), action_digest=self.action_digest(request, None))
        self.engine.emit(self, "WOULD_ASK" if self.engine.dry else "APPROVED", what)
        return True

    def record_undo(self, call_id: str, data: Json) -> None:
        row = next((row for row in self.rows.values() if row["call_id"] == call_id), None)
        if row is None or row["state"] != "APPLIED":
            raise LookupError(f"this step has no applied call {call_id}")
        if self.engine.verify:  # the journal has the data already
            return
        self._set(row, "APPLIED", undo_data=json.dumps(self.engine.clean(data)))

    def read(self, path: str) -> bytes:
        """Read a file relative to the workflow directory. Its digest goes into the trace."""
        data = system.inside(self.engine.root, path).read_bytes()
        self.files.append(path)
        self.record(f"file:{self.engine.where}{path}", hashlib.sha256(data).hexdigest())
        return data

    def now(self) -> float:
        """Return the time of the first execution, also after a resume."""
        name = f"now:{self._clock}"
        self._clock += 1
        if name not in self.trace:
            self.record(name, repr(time.time()))
        return float(self.trace[name])

    def output(self, step: str) -> Json:
        """Return the output of a step of this workflow that succeeded in this run, as JSON. Its digest goes into the trace."""
        id = self.engine.prefix + step
        rows = [row for row in self.engine.journal.attempts(self.run_id) if row["step_id"] == id and row["state"] == "SUCCEEDED"]
        if not rows:
            raise LookupError(f"step {step} has no output in this run")
        self.record(f"output:{id}", hashlib.sha256(rows[-1]["output"].encode()).hexdigest())
        value: Json = json.loads(rows[-1]["output"])
        return value

    def output_path(self, name: str) -> Path:
        outputs = str(self.engine.manifest.data.get("outputs") or "outputs/{run_id}")
        parent = self.engine.dry.folder if self.engine.dry else self.engine.base
        base = (parent / outputs.replace("{run_id}", self.run_id)).resolve()
        path = (base / name).resolve()
        if not path.is_relative_to(base):
            raise ValueError(f"{name} is outside the output directory")
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    # Hooks.

    async def fire(self, event: str, key: str, subject: str, data: Mapping[str, Any], tool: str | None = None) -> str | None:
        """Run the hooks of an event. Return the reason of the first refusal. The trace keeps each result."""
        if self.engine.verify or self.undoing:  # a guard must not block an undo
            return None
        for index, (root, hook) in enumerate(self.engine.hooks):
            if not hooks.matches(hook, event, subject, tool):
                continue
            if self.engine.dry:
                self.engine.emit(self, "WARNING", f"hook {hook.source} {event} is not run. In a live run it can refuse {subject}")
                continue
            name = f"hook:{event}:{key}:{index}"
            if name not in self.trace:
                payload = self.engine.clean({
                    "event": event, "workflow": self.engine.flow_id, "run_id": self.run_id,
                    "step": self.attempt["step_id"], "subject": subject, "data": dict(data)})
                result = await hooks.run(hook, payload, root=root, ask=self.engine.ask_model if self.engine.runner else None,
                                         max_depth=self.limits["max_hook_depth"])
                self.record(name, json.dumps(self.engine.clean([result.decision, result.reason])))
                if result.warning:
                    self.engine.emit(self, "WARNING", f"hook {hook.source} {event}: {result.warning}")
            decision, reason = json.loads(self.trace[name])
            if decision == "deny" and not event.endswith((".after", ".end")):
                return f"hook {hook.source} refused {subject}: {reason or 'no reason'}"
        return None

    async def guard(self, row: Row, request: Request) -> None:
        """Run the call.before hooks. They can refuse the call and cannot permit it."""
        tool = request.target if request.connection == "tool" else None
        what = tool or f"{request.op} {request.target}"
        if reason := await self.fire("call.before", f"{row['ordinal']}:{row['request_digest'][:12]}", what,
                                     {"args": dict(request.args), "call_id": row["call_id"]}, tool):
            self._deny(row, what, reason)

    # Trace and journal rows.

    def record(self, name: str, value: str) -> None:
        """Add one (name, digest) pair to T."""
        if self.trace.get(name) == value:
            return
        if self.engine.verify:
            raise self.engine.diverge(f"{name} changed")
        self.trace[name] = value
        self.save(trace=json.dumps(list(self.trace.items())))

    def save(self, **cols: Any) -> None:
        self.engine.journal.set_attempt(self.attempt["attempt_id"], self.engine.epoch, "RUNNING", "RUNNING", **cols)
        self.attempt.update(cols)

    def ordinal(self) -> int:
        self.next_ordinal += 1
        return self.next_ordinal - 1

    def _set(self, row: Row, new: CallState, **cols: Any) -> None:
        self.engine.journal.set_call(row["call_id"], self.engine.epoch, row["state"], new, **cols)
        row.update({key: value for key, value in cols.items() if key in row}, state=new)

    def plan(self, ordinal: int, request: Request, risk: Risk, *, undo: str | None, irreversible: bool) -> Row:
        """Find the journal row of this call, or insert it as PLANNED."""
        stored = json.dumps(self.safe(request)._asdict(), ensure_ascii=False)
        request_digest = digest("request", json.loads(stored))
        row = self.rows.get(ordinal)
        if self.engine.verify:
            if row is None or row["request_digest"] != request_digest:
                raise self.engine.diverge(f"{self.attempt['step_id']} call {ordinal}: {request.op} {request.target}")
            return row
        if row and (row["request_digest"] == request_digest or self._same(row, request, stored)):
            return row
        if row and ("mutate" in (risk, row["risk"]) or IN_FLOW in (request.connection, json.loads(row["request"])["connection"])):
            raise Refused(f"call {ordinal} changed after a resume. The journal has a different request")
        attempt_id, step_key = self.attempt["attempt_id"], self.attempt["step_key"]
        generation = max(self.engine.journal.generation(self.run_id, step_key, ordinal), row["generation"] + 1 if row else 0)
        cols = {"attempt_id": attempt_id, "ordinal": ordinal, "generation": generation, "risk": risk, "request": stored,
                "request_digest": request_digest, "undo_handler": undo, "irreversible": int(irreversible),
                "external_key": external_key(self.run_id, step_key, ordinal, generation)}
        row = {"call_id": f"call-{secrets.token_hex(8)}", "state": None, "response": None, "undo_data": None} | cols
        if undo:
            cols["undo_handler"] = row["undo_handler"] = self.engine.prefix + undo
        self._set(row, "PLANNED", **cols)
        self.rows[ordinal] = row
        return row

    def _same(self, row: Row, request: Request, stored: str) -> bool:
        """True if the row is of this request, but without a secret that this process did not learn yet."""
        if MARK not in row["request"]:
            return False
        if row["response"] is None:  # it can still be sent: only the exact action of its approval is the same
            with contextlib.suppress(IndexError):
                return bool(self.engine.journal.approval(row["call_id"])["action_digest"] == self.action_digest(request, row["undo_handler"]))
            return False
        first, *middle, last = row["request"].split(MARK)
        at = len(first)
        for part in middle:
            if (at := stored.find(part, at) + len(part)) < len(part):
                return False
        return stored.startswith(first) and stored.endswith(last) and len(stored) - len(last) >= at

    # The call state machine.

    async def call(self, ordinal: int, request: Request, risk: Risk, decision: policy.Decision,
                   prepare: Callable[[], Send], *, undo: str | None = None, irreversible: bool = False) -> Response:
        if risk == "mutate" and CHANGING_TOOL.get():  # it would wait for the end of the tool, and the tool for it
            raise Refused(f"{request.op} {request.target}: a tool with risk=\"mutate\" cannot send a change of its own. Send it in the step, after ctx.agent.run")
        if risk == "mutate" and not self.undoing:
            if undo is None and not irreversible:
                raise ValueError(f"{request.op} {request.target}: set undo or irreversible=True")
            if undo is not None and undo not in self.engine.workflow.undos:
                name = getattr(undo, "__name__", "NAME")
                raise ValueError(f'undo needs the text of @wf.undo("..."), such as undo="{name}", not {"the function" if callable(undo) else repr(undo)}' if not isinstance(undo, str) else
                                 f'undo handler {undo} is not registered. Write @wf.undo("{undo}") above the function that undoes the call')
        row = self.plan(ordinal, request, risk, undo=undo, irreversible=irreversible or self.undoing)
        if row["response"] is not None and row["state"] != "FAILED":
            self.engine.emit(self, "CACHED", f"{request.op} {request.target}")
            response = Response(**json.loads(row["response"]))
            await self._after(row, request, response)  # a crash can come before the hook
            return response
        if row["state"] == "FAILED" or self.engine.verify:
            self._doom()
            raise CallFailed(f"{request.op} {request.target}: the journal has a failure")
        if row["state"] in ("DENIED", "CANCELLED"):
            raise self._refuse(f"{request.op} {request.target}: {row['state']}")
        if risk == "read":
            return await self._dispatch(row, request, decision, prepare)
        async with self._serial:
            return await self._dispatch(row, request, decision, prepare)

    async def _dispatch(self, row: Row, request: Request, decision: policy.Decision,
                        prepare: Callable[[], Send]) -> Response:
        what = f"{request.op} {request.target}"
        self._admit(row, what)
        status = "LIVE" if row["risk"] == "read" else "ALLOWED"
        if again := row["state"] == "UNKNOWN":
            if row["risk"] == "mutate" and not self.engine.repeatable(request.connection):
                raise CallUnknown(f"{what}: {NO_REPEAT}")
            if row["risk"] == "mutate" and decision.gate == "deny":
                raise CallUnknown(f"{what}: the effect is not known, and the policy does not permit the repeat: {decision.reason}")
            if decision.gate == "deny":  # a read that a crash stopped
                self._deny(row, what, decision.reason)
        else:
            if decision.gate != "deny" and not self.undoing and self.engine.over_budget():
                decision = policy.Decision("deny", "budget max_tool_calls is spent")
            if decision.gate == "deny":
                self._deny(row, what, decision.reason)
            await self.guard(row, request)
            if row["state"] == "WAITING_APPROVAL" or (decision.gate == "ask" and not self.approved):
                await self.permit(row, request)
                status = "APPROVED"
        if self.engine.dry:
            reply, undo_data, note = self.engine.dry.answer(request)

            async def send(call_id: str, key: str) -> Response:
                simulated = ToolReply(*reply)
                simulated.undo_data = undo_data
                return simulated

            self.engine.emit(self, "WOULD_ASK" if status == "APPROVED" else "WOULD_SEND", f"{what} ({note})")
        else:
            send = prepare()  # type: ignore[assignment]
        if row["state"] != "UNKNOWN":
            self._set(row, "DISPATCHED", action_digest=self.action_digest(request, row["undo_handler"]), undoing=self.undoing)
        task = asyncio.create_task(self._send(row, send, what))
        self._inflight.add(task)
        task.add_done_callback(lambda done: done.cancelled() or done.exception())
        response = await asyncio.shield(task)  # a kill does not lose the result of a sent request
        if not self.engine.dry:
            self.engine.emit(self, status, f"{what} (sent again with the same key)" if again and row["risk"] == "mutate" else what)
        await self._after(row, request, response)
        return response

    async def _after(self, row: Row, request: Request, response: Response) -> None:
        tool = request.target if request.connection == "tool" else None
        await self.fire("call.after", str(row["ordinal"]), tool or f"{request.op} {request.target}",
                        {"args": dict(request.args), "call_id": row["call_id"], "result": response.body}, tool)

    async def _send(self, row: Row, send: Send, what: str) -> Response:
        """Send, then journal the effect."""
        undo_data: tuple[Json] | None = None
        try:
            reply = await send(row["call_id"], row["external_key"])
            if isinstance(reply, ToolReply):
                undo_data, reply = reply.undo_data, reply.response
        except BlockedRequest as error:
            reply = Response("", "none", None, str(error))
        except Exception as error:
            reply = Response("", "unknown", None, f"{type(error).__name__}: {error}")
        response = Response(row["call_id"], reply.effect, reply.status, self.engine.clean(reply.body))
        if row["risk"] == "read":
            received = response.effect == "applied" or response.status is not None
            effect = "applied" if received else "none"
        else:
            effect = response.effect
            if row["state"] == "UNKNOWN" and effect == "none" and response.status is None:
                effect = "unknown"  # this repeat got no answer. It says nothing about the first try
        detail = f"{what}: status {response.status}: {response.body}"
        if effect == "unknown":
            if row["state"] != "UNKNOWN":
                self._set(row, "UNKNOWN")
            raise CallUnknown(detail)
        stored = json.dumps(response._asdict(), ensure_ascii=False)
        if effect == "none":
            self._set(row, "FAILED", response=stored)
            self._doom()
            raise CallFailed(detail)
        data = self.engine.clean(undo_data[0]) if undo_data else response.body
        self._set(row, "APPLIED", response=stored, undo_data=json.dumps(data, ensure_ascii=False))
        return response

    def _admit(self, row: Row, what: str) -> None:
        if self.closed:
            raise self.closed
        if row["call_id"] in self._doomed:
            self._set(row, "CANCELLED", approval_state="EXPIRED")
            raise self._refuse(f"{what}: cancelled, because a parallel call failed")

    def _doom(self) -> None:
        """A failure cancels the calls that are already planned. A later call of the author is a new decision."""
        self._doomed |= {row["call_id"] for row in self.rows.values() if row["state"] in ("PLANNED", "WAITING_APPROVAL")}

    def _refuse(self, message: str) -> Refused:
        self.refusal = Refused(message)
        return self.refusal

    def _deny(self, row: Row, what: str, reason: str) -> None:
        self._set(row, "DENIED", approval_state="DENIED")
        self.engine.emit(self, "BLOCKED", f"{what}: {reason}")
        raise self._refuse(f"{what}: {reason}")

    def safe(self, request: Request) -> Request:
        """The request without secrets. The names of its fields stay, also if a secret is such a word."""
        return Request(*(self.engine.clean(dump(value)) for value in request))

    def action_digest(self, request: Request, undo: str | None) -> str:
        """Digest of the live request. An approval is valid for this action only. The request has its secrets here: unop can learn one of them after the approval."""
        return digest("action", [self.run_id, self.attempt["step_id"], dump(request._asdict()), undo])

    async def permit(self, row: Row, request: Request) -> None:
        """Return if the action has a valid approval."""
        if refusal := await self._decide(row, request):
            raise self._refuse(f"{request.op} {request.target}: the approval is {refusal}")

    async def _decide(self, row: Row, request: Request, extra: "Sequence[Gate]" = ()) -> str | None:
        """Return None if the action has a valid approval, else 'denied' or 'expired'. Raise Suspend if there is no decision."""
        what, action_digest = f"{request.op} {request.target}", self.action_digest(request, row["undo_handler"])
        journal = self.engine.journal
        if row["state"] == "PLANNED":
            expires_at = int(time.time()) + self.limits["approval_ttl_s"]
            self._set(row, "WAITING_APPROVAL", approval=(f"ap-{secrets.token_hex(6)}", action_digest, expires_at))
        approval, refused = journal.approval(row["call_id"]), False
        if approval["action_digest"] != action_digest:
            raise self._refuse(f"{what}: the approval is for a different action")
        if approval["state"] == "PENDING" and approval["expires_at"] > time.time():
            ballot = open_ballot(journal, self.run_id, approval["approval_id"], self.engine.clean)
            token = BALLOT.set(ballot)
            try:
                answer, actor = await self.engine.ask(Action(action_digest, self.run_id, self.attempt["step_id"], self.safe(request),
                                                             row["undo_handler"], approval["expires_at"]), extra)
            finally:
                BALLOT.reset(token)
            if ballot.lost:  # decide only with the votes that the journal has
                return await self._decide(row, request, extra)
            if answer is None and self.undoing:  # an undo does not wait
                raise self._refuse(f"{what} needs an approval, because nobody approved the call that it undoes. In a terminal: {policy.program()} rollback {self.run_id}")
            if answer is None:
                self.closed = Suspend()
                raise self.closed
            journal.decide(approval["approval_id"], answer, actor)
            approval = journal.approval(row["call_id"])
            refused = answer is False  # also if a different person granted it while this one was asked
        expired = approval["expires_at"] <= time.time()
        if refused or expired or approval["state"] != "GRANTED":
            self._set(row, "DENIED", approval_state="EXPIRED" if expired else None)
            self.engine.emit(self, "DENIED", what)
            return "expired" if expired else "denied"
        return None

    # Settlement.

    def open_calls(self, *states: CallState) -> list[Row]:
        return [row for row in self.rows.values() if row["risk"] == "mutate" and row["state"] in states]

    async def drain(self) -> None:
        """Wait for sent requests. After a kill, wait for KILL_GRACE_S; a remaining request becomes UNKNOWN."""
        if self._inflight:
            await asyncio.wait(self._inflight, timeout=KILL_GRACE_S if self.engine.shared.stop else None)
        for row in self.open_calls("DISPATCHED"):
            self._set(row, "UNKNOWN")

    async def settle(self) -> None:
        """Check the calls after the handler returned. The handler can hide an exception but not a journal state."""
        await self.drain()
        if self.closed:
            raise self.closed
        if unknown := self.open_calls("UNKNOWN"):
            raise CallUnknown(f"{len(unknown)} calls have an unknown effect")
        self.cancel()

    def cancel(self) -> None:
        for row in self.rows.values():
            if row["state"] in ("PLANNED", "WAITING_APPROVAL"):  # also a read that waits: its approval must not stay open
                self._set(row, "CANCELLED", approval_state="EXPIRED")

    async def repeat_unknown(self) -> None:
        """Send again the requests that an earlier process left UNKNOWN. The external key is the same."""
        for row in self.open_calls("UNKNOWN"):
            request = Request(**json.loads(row["request"]))
            if row["call_id"] not in self.stale or not self.engine.repeatable(request.connection) or MARK in row["request"]:
                continue
            driver = self.engine.driver(request.connection)
            if policy.decide(self.layers, request, "mutate").gate != "deny":
                secret = self.engine.login(driver, request)
                try:
                    await self._send(row, lambda _, key: driver.send(request, secret, key, self.limits["request_timeout_s"]), "repeat")
                except (CallFailed, CallUnknown):
                    continue


class ToolReply(Response):
    """Response of a @wf.tool, with the data from ToolContext.record_undo."""

    undo_data: tuple[Json] | None = None

    @property
    def response(self) -> Response:
        return Response(*self)


class Agent:
    """ctx.agent. The journal keeps each agent call as one read call with connection 'agent'."""

    def __init__(self, ctx: StepRun) -> None:
        self._ctx = ctx

    def _compose(self, prompt: str, tools: Sequence[str], context: Sequence[str], model: str | None, agent: str | None,
                 skills: Sequence[str], command: str | None, arguments: str) -> tuple[str, list[str], list[str], str | None]:
        """Add the items of the agent folder. An agent definition can only remove tools."""
        folder = self._ctx.engine.folder
        for kind, table, names in (("agent", folder.agents, [agent] if agent else []), ("skill", folder.skills, skills),
                                   ("command", folder.commands, [command] if command else [])):
            if missing := [name for name in names if name not in table]:
                raise Refused(f"the agent folder has no {kind} {missing[0]}")
        definition = folder.agents[agent] if agent else None
        if definition:
            model = model or definition.model
            if definition.tools is not None:
                permitted = {name.lower() for name in definition.tools}
                tools = [name for name in tools if name.lower() in permitted]
        if command:
            prompt = "\n\n".join(filter(None, [folder.commands[command](arguments), prompt]))
        items = [*folder.instructions, definition.body if definition else "", *rules_for(folder, self._ctx.files),
                 *(folder.skills[name].body for name in skills)]
        if "skill" in tools and (names := catalog(folder)):
            items.append(f"Skills that the tool 'skill' can load:\n{names}")
        return prompt, [*filter(None, items), *context], list(tools), model

    async def _steers(self, ordinal: int, *, late: bool = False, take: bool = True) -> list[str]:
        """Return the directives of the operator for this agent call. They are text: tools and policy do not change.

        The place is the step and the ordinal, thus a resume, a retry, and verify find the same directives.
        late: directives that came after the start of the call.
        """
        ctx, journal = self._ctx, self._ctx.engine.journal
        first = f"{ctx.attempt['step_key']}:{ordinal}"
        place = f"{first}:late" if late else first
        if take and not ctx.engine.verify:
            journal.take_steers(ctx.run_id, ctx.engine.epoch, place, None if late else f"{first}:late")
        messages: list[Json] = []
        for row in journal.steers(ctx.run_id, place):
            message = ctx.engine.clean(row["message"])
            if reason := await ctx.fire("steer.received", f"{ordinal}:{row['steer_id']}", message,
                                        {"message": message, "actor": row["actor"]}):
                journal.refuse_steer(ctx.run_id, ctx.engine.epoch, row["steer_id"])
                ctx.engine.emit(ctx, "WARNING", reason)
                continue
            messages.append(message)
        name, value = f"steer:{ordinal}" + (":late" if late else ""), digest("steer", messages)
        if messages and ctx.trace.get(name) != value:
            ctx.record(name, value)
            ctx.engine.emit(ctx, "STEERED", f"{len(messages)} directives from the operator")
        return [f"Directive from the operator of this run: {message}" for message in messages]

    async def run(self, prompt: str = "", *, output_type: Any = str, tools: Sequence[str] = (), context: Sequence[str] = (),
                  model: str | None = None, agent: str | None = None, skills: Sequence[str] = (),
                  command: str | None = None, arguments: str = "") -> Any:
        ctx, engine = self._ctx, self._ctx.engine
        runner = engine.runner
        if runner is None:
            raise Refused("no agent runner. Set Workflow(runner=...) or the manifest key runner")
        try:
            prompt, context, tools, model = self._compose(prompt, tools, context, model, agent, skills, command, arguments)
        except FolderError as error:
            raise Refused(str(error)) from error
        spec = engine.runner_spec(model)
        engine.check_runner(spec)
        layers = [*ctx.layers, policy.Layer("agent_call", {"tools": list(tools)})]
        specs = [await engine.tool_spec(name) for name in tools]
        safe: Any = engine.clean([prompt, list(context)])
        request = AgentRequest(safe[0], safe[1], output_type, specs, spec)
        adapter = TypeAdapter[Any](output_type)
        ordinal = ctx.ordinal()
        scope = Scope(engine.manifest.name, ctx.run_id, ctx.attempt["step_id"])
        if engine.session:
            name = f"session:{ordinal}"
            if name not in ctx.trace:
                if engine.verify:
                    raise engine.diverge(f"{name} is not in the journal")
                text, items = await engine.session.hydrate(scope, request)
                ctx.record(name, json.dumps(engine.clean([text, list(items)]), ensure_ascii=False))
            safe = json.loads(ctx.trace[name])
        started = ordinal in ctx.rows  # the request of a started call does not change
        safe = [safe[0], [*await self._steers(ordinal, take=not started), *safe[1]]]
        request = request._replace(prompt=safe[0], context=safe[1])
        ctx.record(f"prompt:{ordinal}", digest("prompt", safe))
        ctx.record(f"runner:{ordinal}", digest("runner", dump(spec)))
        ctx.record(f"tools:{ordinal}", digest("tools", dump(specs)))
        what = Request("agent", "RUN", f"{spec.adapter}:{spec.model}", {
            "prompt": safe[0], "context": safe[1], "tools": list(tools), "output": digest("schema", adapter.json_schema())})
        row = ctx.plan(ordinal, what, "read", undo=None, irreversible=False)
        if engine.verify:
            await self._steers(ordinal, late=True)
        if row["state"] == "APPLIED":
            while (made := ctx.rows.get(ctx.next_ordinal)) and json.loads(made["request"])["connection"] == "tool":
                ctx.next_ordinal += 1  # skip the tool calls that this agent call made
            engine.emit(ctx, "CACHED", f"agent {what.target}")
            body = json.loads(row["response"])["body"]
            await ctx.fire("agent.after", str(ordinal), what.target, {"output": body})
            return adapter.validate_python(body)
        if row["state"] in ("DENIED", "CANCELLED"):
            raise ctx._refuse(f"agent {what.target}: {row['state']}")
        if row["state"] == "FAILED" or engine.verify:
            raise CallFailed("the journal has a failed agent call")
        if row["state"] == "PLANNED":
            if reason := await ctx.fire("agent.before", str(ordinal), what.target, {"prompt": request.prompt}):
                ctx._deny(row, f"agent {what.target}", reason)
            ctx._set(row, "DISPATCHED")
        usage: tuple[int | None, int | None, str] | None = None
        try:
            done = await self._loop(ordinal, request, layers, spec, started)
            counts = [done.usage.get(name) for name in ("input_tokens", "output_tokens")]
            usage = counts[0], counts[1], engine.clean(done.reported_model)
            if ctx.refusal:  # the runner cannot hide a refusal by a person or by policy
                raise ctx.refusal
            output = adapter.validate_python(done.output)
        except CallUnknown:  # not a failure of the agent: the operator must see the unknown call again
            raise
        except Exception as error:
            ctx._set(row, "FAILED", usage=usage)  # a wrong output also used tokens
            if isinstance(error, ValidationError):
                raise CallFailed(f"the agent output does not match {output_type}: {error}") from error
            raise
        body = engine.clean(adapter.dump_python(output, mode="json"))
        ctx._set(row, "APPLIED", response=json.dumps({"body": body, "model": done.reported_model,
                                                      "usage": dict(done.usage)}, ensure_ascii=False), usage=usage)
        engine.emit(ctx, "LIVE", f"agent {what.target}")
        await ctx.fire("agent.after", str(ordinal), what.target, {"output": body})
        if engine.session:
            try:
                await engine.session.dehydrate(scope, request, body)
            except Exception as error:  # the output is committed; a memory failure must not repeat the agent call
                engine.emit(ctx, "WARNING", f"session dehydrate: {type(error).__name__}: {error}")
        return adapter.validate_python(body)

    async def _loop(self, ordinal: int, request: AgentRequest, layers: Sequence[policy.Layer], spec: RunnerSpec,
                    started: bool) -> Any:
        ctx, runner = self._ctx, self._ctx.engine.runner
        assert runner is not None
        if ctx.engine.dry and not isinstance(runner, MockAgentRunner):
            runner = ctx.engine.dry.runner(ctx.attempt["step_id"], request.output_type)
        planned: dict[str, int] = {}

        async def invoke(call: ToolCall) -> Json:
            position = planned.pop(call.id) if call.id in planned else ctx.ordinal()
            return (await self._tool(call, position, request.tools, layers)).body

        saved = self._saved(ordinal)
        result: Any = None
        if not saved:
            if started and spec.capabilities.mid_step_resume == "restart_step":  # this runner has no other resume
                request = request._replace(steers=await self._steers(ordinal, late=True))
            result = await runner.start(request, invoke)
        while saved or isinstance(result, AgentSuspended):
            if not saved:
                saved = {"agent": ordinal, "data": base64.b64encode(result.continuation).decode(),
                         "pending": [[call._asdict(), ctx.ordinal()] for call in result.pending]}
                envelope = json.dumps(ctx.engine.clean(dump(saved))).encode()
                ctx.save(continuation=envelope, continuation_digest=hashlib.sha256(envelope).hexdigest(),
                         adapter_version=spec.version)
            pending = [(ToolCall(**call), position) for call, position in saved["pending"]]
            planned |= {call.id: position for call, position in pending}
            ctx.next_ordinal = max(ctx.next_ordinal, *(position + 1 for _, position in pending))
            waiting = None
            for call, position in pending:  # make each approval visible before the run suspends
                try:
                    await self._decide(call, position, request.tools, layers)
                except Suspend as error:
                    waiting = error
            if waiting:
                raise waiting
            decisions = {call.id: True for call, _ in pending}  # a denial raises Refused: the adapter does not continue
            request = request._replace(steers=await self._steers(ordinal, late=True))
            result = await runner.resume(request, base64.b64decode(saved["data"]), decisions, invoke)
            saved = None
        return result

    def _saved(self, ordinal: int) -> dict[str, Any] | None:
        raw = self._ctx.attempt["continuation"]
        if raw is None:
            return None
        if hashlib.sha256(raw).hexdigest() != self._ctx.attempt["continuation_digest"]:
            raise Refused("the continuation does not match continuation_digest")
        saved: dict[str, Any] = json.loads(raw)
        return saved if saved["agent"] == ordinal else None

    def _resolve(self, call: ToolCall, specs: Sequence[ToolSpec],
                 layers: Sequence[policy.Layer]) -> tuple[ToolSpec, Request, policy.Decision]:
        spec = next((spec for spec in specs if spec.name == call.tool), None)
        if spec is None:
            raise Refused(f"tool {call.tool} is not available to this agent")
        args = self._ctx.engine.tool_args(call.tool, call.args)
        decision = policy.decide_tool(layers, call.tool, spec.risk)
        if call.caller == "program" and spec.risk == "mutate":
            decision = policy.Decision("deny", "a generated program can call read-only tools only")
        return spec, Request("tool", "CALL", call.tool, dump(args)), decision  # type: ignore[arg-type]

    async def _decide(self, call: ToolCall, ordinal: int, specs: Sequence[ToolSpec], layers: Sequence[policy.Layer]) -> None:
        ctx = self._ctx
        spec, request, decision = self._resolve(call, specs, layers)
        row = ctx.plan(ordinal, request, spec.risk, undo=spec.undo, irreversible=spec.irreversible)
        if row["state"] in ("PLANNED", "WAITING_APPROVAL"):
            if decision.gate == "deny":
                ctx._deny(row, f"tool {call.tool}", decision.reason)
            await ctx.guard(row, request)
            if decision.gate == "ask":
                await ctx.permit(row, request)

    async def _tool(self, call: ToolCall, ordinal: int, specs: Sequence[ToolSpec], layers: Sequence[policy.Layer]) -> Response:
        ctx = self._ctx
        spec, request, decision = self._resolve(call, specs, layers)
        args = ctx.engine.tool_args(call.tool, call.args)
        refusal = ctx.refusal

        async def send(call_id: str, key: str) -> Response:
            context = ToolCallContext(call_id)
            token = CHANGING_TOOL.set(spec.risk == "mutate")
            try:
                reply = ToolReply("", "applied", None, dump(await ctx.engine.call_tool(call.tool, context, args, key)))
            finally:
                CHANGING_TOOL.reset(token)
            reply.undo_data = context.undo_data
            return reply

        try:
            return await ctx.call(ordinal, request, spec.risk, decision, lambda: send, undo=spec.undo,
                                  irreversible=spec.irreversible)
        except Refused:
            if call.caller == "program":  # the program gets the refusal; the step can continue
                ctx.refusal = refusal
            raise


def arguments_model(name: str, handler: Callable[..., Any]) -> Any:
    """Build the argument model of a tool from its signature. The first parameter is the ToolContext.

    The docstring becomes the schema description, which a runner shows to the model.
    """
    parameters = list(inspect.signature(handler).parameters.values())[1:]
    hints = get_type_hints(handler)
    fields: dict[str, Any] = {p.name: (hints.get(p.name, Any), ... if p.default is p.empty else p.default)
                              for p in parameters}
    return create_model(name, __config__=ConfigDict(extra="forbid"), __doc__=inspect.getdoc(handler), **fields)
