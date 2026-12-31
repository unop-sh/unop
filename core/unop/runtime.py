"""Workflow, run, replay, resume, and rollback."""

import asyncio
import contextlib
import copy
import hashlib
import json
import re
import secrets
import sys
import time
import traceback
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from contextvars import ContextVar
from types import ModuleType, SimpleNamespace
from typing import Any, Literal, NamedTuple, get_type_hints

from pydantic import BaseModel, TypeAdapter, ValidationError

from . import plugins, policy, routes
from .contracts import (Action, AgentFolder, AgentRequest, AgentRunner, AgentSuspended, ApprovalDriver, AttemptState, ConnectionDriver, EventSink, Handler, Json,
                        Request, Risk, RunnerSpec, RunState, SecretProvider, SessionDriver, ToolProvider, ToolSpec)
from .defaults.approval import IN_FLOW, VOTE, CliApprovalDriver, Vote
from .defaults.mock_runner import MockAgentRunner
from .defaults.http import HttpDriver, proxy_login
from .defaults.secrets import SCHEMES, LocalSecretProvider, Redactor
from .execution import (Diverged, Refused, StepRun, Suspend, arguments_model, dump,
                        external_key as external_key)
from .dryrun import DryRun
from .folder import read_skill
from .hooks import Hook
from .journal import AdmissionClosed, Journal, Row
from .manifest import Manifest, ManifestError, authored as authored, digest

VERSION = "0.1.0"
POLL_S = 0.2
MAX_BACKOFF_S = 60.0
SINK_S = 10.0  # maximum time for one event
MAX_RECEIPT = 300  # characters of the evidence of one approval driver
UNDO, HOOK = "undo:", "hook:run"
LOST = "a different branch was first, or a different branch failed"
INTERNAL = (UNDO, HOOK)  # attempts that are not steps of the author


type Gate = tuple[str, ApprovalDriver]


class StepFailed(Exception):
    """A step failed, and its applied calls are undone."""


class RunError(Exception):
    """The command is not valid for this run."""


class NeedsOperator(BaseException):
    """A mutation has an unknown effect."""


class UndoFailed(BaseException):
    """An undo handler failed. The rollback stops there."""


class Stopped(BaseException):
    """A kill or the time budget stopped the run."""


def step_key(scope_id: str, workflow_id: str, step_id: str, user_key_or_ordinal: str | int) -> str:
    """K = H("key", [arguments in order])."""
    return digest("key", [scope_id, workflow_id, step_id, user_key_or_ordinal])


def fingerprint(step_input: Json, code_digest: str, lock_digest: str, resolved_step_config: Json,
                unop_version: str) -> str:
    """F = H("fp", [arguments in order])."""
    return digest("fp", [step_input, code_digest, lock_digest, resolved_step_config, unop_version])


def lock_digest(manifest: Manifest) -> str:
    """Digest of the uv lock file of the script or of its directory."""
    path = manifest.workflow_path
    for lock in (path.with_name(path.name + ".lock"), path.with_name("uv.lock")):
        if lock.exists():
            return hashlib.sha256(lock.read_bytes()).hexdigest()
    return ""


class Branch:
    """One parallel branch of a route. The tasks of the branch and of the branches in it have it in their context."""

    def __init__(self, target: str, parent: "Branch | None") -> None:
        self.target, self.parent = target, parent
        self.lost = False  # a different branch succeeded first, or this branch cannot have an effect now
        self.tasks: set[asyncio.Task[Any]] = set()  # tasks that execute a step of the branch

    def chain(self) -> "list[Branch]":
        return [self, *(self.parent.chain() if self.parent else [])]


BRANCH: ContextVar[Branch | None] = ContextVar("branch", default=None)


def _branches() -> list[Branch]:
    return branch.chain() if (branch := BRANCH.get()) else []


def _lost() -> bool:
    return any(branch.lost for branch in _branches())


class StepSpec(NamedTuple):
    id: str
    handler: Handler
    key: str | None
    scope: Literal["run", "workflow"]
    connections: Sequence[str] | None
    retries: int
    backoff_s: float = 0


class Tool(NamedTuple):
    handler: Handler
    risk: Risk
    undo: str | None
    irreversible: bool
    arguments: Any  # pydantic model


class Workflow:
    """Handlers: step(ctx, *args), tool(tool_ctx, **args), undo(ctx, undo_data), main(ctx).

    Without main, steps run in definition order with ctx only. undo_data defaults to Response.body.
    """

    def __init__(self, name: str | None = None, *, runner: AgentRunner | None = None) -> None:
        self.name = name
        self.runner = runner
        self.steps: dict[str, StepSpec] = {}
        self.tools: dict[str, Tool] = {}
        self.undos: dict[str, Handler] = {}
        self.entry: Handler | None = None
        self.engine: ContextVar[Engine | None] = ContextVar("engine", default=None)  # parallel subflows share this object

    @staticmethod
    def _add(table: dict[str, Any], id: str, value: Any) -> None:
        if not re.fullmatch(r"[a-z][a-z0-9_]*", id):
            raise ValueError(f"{id!r} is not a snake_case ID")
        if id in table:
            raise ValueError(f"{id} is registered two times")
        table[id] = value

    def step(self, id: str, *, key: str | None = None, scope: Literal["run", "workflow"] = "run",
             connections: Sequence[str] | None = None, retries: int = 0,
             backoff_s: float = 0) -> Callable[[Handler], Handler]:
        """backoff_s: wait before the first retry. Each subsequent wait is two times longer, with a maximum of 60 s."""
        def register(handler: Handler) -> Handler:
            spec = StepSpec(id, handler, key, scope, connections, retries, backoff_s)
            self._add(self.steps, id, spec)

            async def call(_: Any, *args: Any) -> Any:
                engine = self.engine.get()
                if engine is None:
                    raise RuntimeError("a step runs only in 'unop run'")
                return await engine.step(spec, args)

            return call

        return register

    def tool(self, *, risk: Risk = "mutate", undo: str | None = None,
             irreversible: bool = False) -> Callable[[Handler], Handler]:
        def register(handler: Handler) -> Handler:
            if risk == "mutate" and undo is None and not irreversible:
                raise ValueError(f"tool {handler.__name__}: set undo or irreversible=True")
            self._add(self.tools, handler.__name__,
                      Tool(handler, risk, undo, irreversible, arguments_model(handler.__name__, handler)))
            return handler

        return register

    def undo(self, name: str) -> Callable[[Handler], Handler]:
        def register(handler: Handler) -> Handler:
            self._add(self.undos, name, handler)
            return handler

        return register

    def main(self, fn: Handler) -> Handler:
        self.entry = fn
        return fn

    def load(self, manifest: Manifest, flow: str) -> "Workflow":
        """Load a subflow in the same place as this workflow."""
        return load_workflow(manifest, flow)

    def tool_spec(self, name: str) -> ToolSpec:
        if name not in self.tools:
            raise Refused(f"tool {name} is not registered")
        tool = self.tools[name]
        return ToolSpec(name, tool.arguments.model_json_schema(), tool.risk, tool.undo, tool.irreversible)

    def tool_args(self, name: str, args: Mapping[str, Json]) -> dict[str, Any]:
        model = self.tools[name].arguments.model_validate(dict(args))
        return {field: getattr(model, field) for field in type(model).model_fields}

    def cli(self) -> None:
        """Run this file: python workflow.py [--json]."""
        from .cli import main

        sys.exit(main(["run", str(sys.modules["__main__"].__file__), *sys.argv[1:]]))


def load_workflow(manifest: Manifest, flow: str = "") -> Workflow:
    """Execute the workflow file. Execute the same bytes that code_digest covers.

    shortcut: modules that the workflow imports from its directory are not in code_digest.
    """
    path = manifest.workflow_path
    source = path.read_bytes()
    if hashlib.sha256(source).hexdigest() != manifest.code_digest:
        raise ManifestError(f"{path} changed after the digest was computed")
    module = ModuleType(f"unop_workflow{flow and ':' + flow}")
    module.__file__ = str(path)
    sys.modules[module.__name__] = module
    if str(path.parent) not in sys.path:
        sys.path.insert(0, str(path.parent))
    try:
        exec(compile(source, str(path), "exec"), module.__dict__)
    except Exception as error:
        lines = [line for frame, line in traceback.walk_tb(error.__traceback__) if frame.f_code.co_filename == str(path)]
        raise ManifestError(f"{path}{f':{lines[-1]}' if lines else ''}: the file raised {type(error).__name__}: {error}") from error
    found = {id(value): value for value in vars(module).values() if isinstance(value, Workflow)}
    if len(found) != 1:
        raise ManifestError(f"{path}: expected one Workflow object, found {len(found)}")
    return next(iter(found.values()))


class Verdict(BaseModel):
    """The answer of a runner to a prompt hook."""

    decision: Literal["allow", "deny"]
    reason: str


class Shared:
    """State of one run that its engine and the engines of its subflows have in common."""

    def __init__(self) -> None:
        self.stop: str | None = None
        self.paused = False
        self.asking = asyncio.Lock()  # a person gets one question at a time, also from parallel steps
        self.steps: set[asyncio.Task[Any]] = set()  # tasks that execute a step
        self.aborting: set[asyncio.Task[Any]] = set()  # tasks that undo a step
        self.attempts: dict[asyncio.Task[Any] | None, StepRun] = {}  # the innermost attempt of each task
        self.closing: Literal["suspend", "abort"] | None = None  # the run ends: no step starts
        self.spent: dict[str, int] = {}  # calls of each flow
        self.divergence: str | None = None
        self.redactor = Redactor([])
        self.secrets: dict[tuple[str, str], str] = {}
        self.visited: set[str] = set()
        self.flows: dict[str, Workflow] = {}


class Engine:
    """Owner of one run in this process. With verify=True it reads the journal and does not write or send.

    A subflow has its own engine with a parent. Its steps have the prefix '<name>/' and are in the same run.
    """

    def __init__(self, journal: Journal, manifest: Manifest, layers: Sequence[policy.Layer], workflow: Workflow,
                 run_id: str, epoch: int, *, verify: bool = False, on_trace: Callable[[Row], None] | None = None,
                 parent: "Engine | None" = None, name: str = "", variables: Mapping[str, Json] | None = None,
                 number: int = 0, dry: DryRun | None = None) -> None:
        self.journal, self.manifest, self.layers = journal, manifest, layers
        self.workflow, self.run_id, self.epoch, self.verify = workflow, run_id, epoch, verify
        self.parent = parent
        self.dry: DryRun | None = parent.dry if parent else dry
        self.shared: Shared = parent.shared if parent else Shared()
        self.prefix: str = f"{parent.prefix}{name}/" if parent else ""
        self.flow_id: str = f"{parent.flow_id}/{name}" if parent else manifest.name
        self.flow_key: str = f"{parent.flow_key}/{name}#{number}" if parent else manifest.name  # one for each call of a subflow
        self.root = manifest.workflow_path.parent
        self.base: Path = parent.base if parent else self.root
        self.where = f"{self.root.relative_to(self.base)}/" if self.root != self.base else ""
        self.runner: AgentRunner | None = workflow.runner or (None if self.dry else load_runner(manifest, layers)) or (
            parent.runner if parent else None)
        if self.dry and (self.runner or manifest.data.get("runner")) and not isinstance(self.runner, MockAgentRunner):
            self.runner = self.dry  # type: ignore[assignment]  # it gives one runner for each step: see Agent._loop
        self.model: Json = manifest.data.get("model") or (parent.model if parent else None)
        self.folder: AgentFolder = manifest.folder if manifest.folder.files or not parent else parent.folder
        above: list[tuple[Path, Hook]] = parent.hooks if parent else []
        self.hooks: list[tuple[Path, Hook]] = [*above, *(hook for hook in manifest.hooks if hook not in above)]
        if self.folder.skills:
            async def skill(_: Any, name: str, file: str | None = None) -> str:
                """Load the full text of a skill, or of one file of that skill."""
                return read_skill(self.folder, name, file)

            workflow.tools.setdefault("skill", Tool(skill, "read", None, False, arguments_model("skill", skill)))
        names = [] if self.dry else policy.approval_drivers(layers)
        self._gates: list[Gate] = parent._gates if parent else [
            (name, plugins.start("approval", name, policy.operator_files(layers), layers)) for name in names] or [("terminal", CliApprovalDriver())]
        session = None if self.dry else manifest.data.get("session")
        self.session: SessionDriver | None = plugins.start("session", str(session), layers) if session else (
            parent.session if parent else None)
        self._sinks: dict[str, EventSink] = {} if parent or self.dry else {
            name: plugins.start("events", name, layers) for name in policy.event_sinks(layers)}
        self._toolsets: dict[str, ToolProvider] = {}
        given: Any = {"vars": variables} if parent or variables is not None else json.loads(journal.run(run_id)["input"] or "null") or {}
        own: Any = manifest.data.get("vars") or {}
        self.vars: Mapping[str, Json] = {**(parent.vars if parent else {}), **own,
                                         **(given.get("vars") or {})}
        # A copy: a workflow that changes it does not change the settings of a plugin.
        self.config: Mapping[str, Json] = copy.deepcopy({key: manifest.data.get(key) or {} for key in ("custom", "plugins")})
        self.trace: list[Row] = parent.trace if parent else []
        self.error: BaseException | None = None
        self._on_trace = on_trace
        self._budget = policy.effective_budget(layers)
        self.shared.spent.setdefault(self.flow_id, sum(
            json.loads(call["request"])["connection"] not in ("agent", IN_FLOW) for call in journal.run_calls(
                run_id, ["APPLIED", "FAILED", "UNKNOWN", "UNDONE"]) if call["step_id"].startswith(self.prefix)))
        self._drivers: dict[str, ConnectionDriver] = {}
        self._counts: Counter[str] = Counter()
        self._flow_calls: Counter[str] = Counter()
        self._lock_digest: str = parent._lock_digest if parent else lock_digest(manifest)

    # Services for StepRun.

    def emit(self, ctx: StepRun | None, status: str, detail: str, step: str = "") -> None:
        row = {"step": ctx.attempt["step_id"] if ctx else step, "status": status, "detail": self.shared.redactor.redact(detail)}
        self.trace.append(row)
        if self._on_trace:
            self._on_trace(row)

    def clean(self, value: Any) -> Any:
        """Remove each known secret from a JSON value."""
        return self.shared.redactor.clean(value)

    def _type(self, connection: str) -> str:
        table: Any = self.manifest.data.get("connections") or {}
        return str(table.get(connection, {}).get("type", "http"))

    def driver(self, connection: str) -> ConnectionDriver:
        if connection not in self._drivers:
            make = plugins.planned_driver if self.dry else plugins.connection_driver
            self._drivers[connection] = driver = make(self._type(connection), self.layers, connection)
            if isinstance(driver, plugins.Absent):
                self.emit(None, "WARNING", f"connection {connection}: a real run needs a plugin that provides connection:{driver.type}")
        return self._drivers[connection]

    def repeatable(self, connection: str) -> bool:
        """True if a request with an unknown effect can be sent again. A tool cannot prove that."""
        return connection != "tool" and self.driver(connection).idempotent

    def added_gate(self, name: str | None) -> list[Gate]:
        """The gate that ctx.approve(driver=...) adds. It is never in _gates, thus it applies to one question only."""
        if name is None or name in policy.approval_drivers(self.layers):
            return []
        if self.dry:
            plugins.find(f"approval:{name}", self.layers)
            return []
        return [(name, plugins.start("approval", name, policy.operator_files(self.layers), self.layers))]

    async def ask(self, action: Action, extra: Sequence[Gate] = ()) -> tuple[bool | None, str]:
        """Each driver must return True. None: no decision. Also return the actor: the names of the drivers with their receipts."""
        if self.dry:
            return True, "dry run"
        actors: dict[str, str] = {}  # only the drivers that decided
        answer: bool | None = None
        async with self.shared.asking:
            gates = [*self._gates, *extra]
            for name, driver in gates:
                vote = None if isinstance(driver, CliApprovalDriver) else Vote(len(gates) == 1)
                token = VOTE.set(vote)
                try:
                    answer = await driver.ask(action)
                finally:
                    VOTE.reset(token)
                if answer is None:
                    break
                answer, actors[name] = answer is True, name
                if receipt := self._receipt(name, driver, action):
                    actors[name] = f"{name} ({receipt})"
                elif vote and vote.person:
                    actors[name] = f"{name} (terminal)"
                if not answer:
                    break
        return answer, "+".join(actors.values())

    def _receipt(self, name: str, driver: ApprovalDriver, action: Action) -> str:
        """The evidence of an ApprovalReceipt as one safe line. It never changes the decision."""
        if (read := getattr(driver, "receipt", None)) is None:
            return ""
        try:
            text = read(action.digest)
            if text is not None and not isinstance(text, str):
                raise TypeError(f"expected a text, got {type(text).__name__}")
        except Exception as error:
            self.emit(None, "WARNING", f"approval {name} gave no receipt: {type(error).__name__}: {error}", action.step_id)
            return ""
        redact = self.shared.redactor.redact
        line = "".join(character for character in redact(text or "") if character.isprintable())
        return redact(line)[:MAX_RECEIPT]  # again: a removed character can have split a secret

    def runner_spec(self, model: str | None) -> RunnerSpec:
        """[models] maps a name of an agent folder to a model of the runner."""
        assert self.runner
        name, models = str(model or self.model or ""), self.manifest.data.get("models")
        return self.runner.spec(str(models.get(name, name)) or None if isinstance(models, Mapping) else name or None)

    async def ask_model(self, prompt: str) -> tuple[bool, str]:
        """Ask the runner for a decision, without tools."""
        assert self.runner
        spec = self.runner_spec(None)

        async def refuse(call: Any) -> Json:
            raise Refused("a hook has no tools")

        done = await self.runner.start(AgentRequest(prompt, [], Verdict, [], spec), refuse)
        if isinstance(done, AgentSuspended):
            return False, "the runner did not answer"
        verdict = Verdict.model_validate(done.output)
        return verdict.decision == "allow", verdict.reason

    def _toolset(self, name: str) -> tuple[ToolProvider, str]:
        set_name, _, tool = name.partition("__")
        if set_name not in self._toolsets:
            self._toolsets[set_name] = plugins.start("tools", set_name, self.layers)
        return self._toolsets[set_name], tool

    def _is_plugin_tool(self, name: str) -> bool:
        return "__" in name and name not in self.workflow.tools

    async def tool_spec(self, name: str) -> ToolSpec:
        if not self._is_plugin_tool(name):
            return self.workflow.tool_spec(name)
        if self.dry:  # the provider does not start, thus its risk and its arguments are not known
            return ToolSpec(name, {}, "mutate", None, True)
        provider, tool = self._toolset(name)
        spec = next((spec for spec in await provider.tools() if spec.name == tool), None)
        if spec is None:
            raise Refused(f"tool {name} is not available")
        return spec._replace(name=name, irreversible=spec.irreversible or (spec.risk == "mutate" and spec.undo is None))

    def tool_args(self, name: str, args: Mapping[str, Json]) -> dict[str, Any]:
        """The provider validates the arguments of its own tools."""
        return dict(args) if self._is_plugin_tool(name) else self.workflow.tool_args(name, args)

    async def call_tool(self, name: str, context: Any, args: Mapping[str, Any], key: str) -> Any:
        if self._is_plugin_tool(name):
            provider, tool = self._toolset(name)
            return await provider.call(tool, args, key)
        return await self.workflow.tools[name].handler(context, **args)

    def login(self, driver: ConnectionDriver, request: Request) -> str | None:
        """The secret of the request. The redactor then also knows the login of the proxy."""
        if isinstance(driver, HttpDriver) and driver.proxy and (login := proxy_login(driver.proxy)) and self.shared.secrets.get(("proxy", "")) != login:
            self.shared.secrets["proxy", ""] = login
            self.shared.redactor = Redactor(self.shared.secrets.values())
        return self.secret(request) if request.secret_ref else None

    def secret(self, request: Request) -> str:
        """Resolve the secret of a request that policy.decide permitted, thus for a bound origin."""
        assert request.secret_ref
        if self._type(request.connection) == "http":
            origin = "{}://{}:{}".format(*policy.origin(request.target))
        else:
            origin = policy.split(request.target)[0]
        key = request.secret_ref, origin
        source = request.secret_ref.partition("://")[0]
        if key not in self.shared.secrets or source == "oauth":  # an access token can expire during the run
            provider: SecretProvider = LocalSecretProvider() if source in SCHEMES else plugins.start(
                "secret", source, self.layers)
            value = provider.resolve(key[0], origin=origin)
            if (old := self.shared.secrets.get(key)) not in (None, value):
                self.shared.secrets[f"{key[0]} {len(self.shared.secrets)}", origin] = str(old)  # the redactor also keeps the earlier token
            self.shared.secrets[key] = value
            self.shared.redactor = Redactor(self.shared.secrets.values())
        return self.shared.secrets[key]

    def over_budget(self) -> bool:
        """Count one call. Return True if the budget is spent."""
        spent = self.parent.over_budget() if self.parent else False
        self.shared.spent[self.flow_id] += 1
        limit = self._budget.get("max_tool_calls")
        return spent or (limit is not None and self.shared.spent[self.flow_id] > limit)

    def check_runner(self, spec: RunnerSpec) -> None:
        if policy.requires_strict_outputs(self.layers) and spec.capabilities.structured_outputs != "strict":
            raise Refused(f"operator policy requires strict outputs; {spec.adapter} is {spec.capabilities.structured_outputs}")

    def diverge(self, detail: str) -> Diverged:
        self.shared.divergence = self.shared.divergence or self.shared.redactor.redact(detail)
        return Diverged(detail)

    # Subflows.

    def subflow(self, name: str, /, **variables: Json) -> Awaitable[Any]:
        """Run the steps of a subflow in this run. Return its output. The call order gives its number."""
        flow = self._flow(name, {**self._flow_vars(name), **variables}, self._flow_calls[name])
        self._flow_calls[name] += 1

        async def run() -> Any:
            return self.clean(dump(await flow._main()))

        return run()

    def _flow_vars(self, name: str) -> Mapping[str, Json]:
        own: Any = self.manifest.subflows[name].data.get("vars") if name in self.manifest.subflows else None
        return {**self.vars, **(own or {})}

    def _flow(self, name: str, variables: Mapping[str, Json], number: int = 0) -> "Engine":
        manifest = self.manifest.subflows.get(name)
        if manifest is None:
            raise RunError(f"the manifest has no subflow {name}")
        flow_id = f"{self.flow_id}/{name}"
        if flow_id not in self.shared.flows:
            self.shared.flows[flow_id] = self.workflow.load(manifest, flow_id)
        layers = policy.flow_layers(self.layers, manifest.data, authored(manifest))
        return Engine(self.journal, manifest, layers, self.shared.flows[flow_id], self.run_id, self.epoch,
                      verify=self.verify, on_trace=self._on_trace, parent=self, name=name, variables=variables, number=number)

    def owner(self, id: str, attempt: Row | None = None) -> tuple["Engine", str]:
        """Return the engine of the subflow that has this step or undo handler, and the local ID."""
        local = id.removeprefix(self.prefix)
        name, slash, _ = local.partition("/")
        if not slash:
            return self, local
        stored = dict(json.loads(attempt["trace"] or "[]")).get("vars") if attempt else None
        return self._flow(name, json.loads(stored) if stored else self._flow_vars(name)).owner(id, attempt)

    # Steps.

    def _layers(self, spec: StepSpec) -> Sequence[policy.Layer]:
        if spec.connections is None:
            return self.layers
        table: Any = self.manifest.data.get("connections") or {}
        return [*self.layers, policy.Layer("step", {"connections": {name: table[name] for name in spec.connections}})]

    async def step(self, spec: StepSpec, args: Sequence[Any]) -> Any:
        task = asyncio.current_task()
        assert task
        if self.shared.closing or _lost():
            raise asyncio.CancelledError
        owners = [self.shared.steps, *(branch.tasks for branch in _branches())]
        for tasks in owners:
            tasks.add(task)
        try:
            return await self._step(spec, args)
        finally:
            for tasks in owners:
                tasks.discard(task)

    def _key(self, spec: StepSpec, ordinal: int = 0) -> str:
        return step_key(self.run_id if spec.scope == "run" else self.flow_key, self.flow_key, spec.id, ordinal if spec.key is None else spec.key)

    async def _step(self, spec: StepSpec, args: Sequence[Any]) -> Any:
        key, id = self._key(spec, self._counts[spec.id]), self.prefix + spec.id
        self._counts[spec.id] += 1
        self.shared.visited.add(key)
        config: dict[str, Json] = {"key": spec.key, "scope": spec.scope, "retries": spec.retries, "manifest": self.manifest.manifest_digest}
        if spec.backoff_s:
            config["backoff_s"] = spec.backoff_s
        if self.vars != (self.manifest.data.get("vars") or {}):
            config["vars"] = self.clean(self.vars)
        if self.parent:  # the subflow uses the runner, folder, and hooks of its parents
            config["parents"] = self._parents()
        prints = fingerprint(self.clean(dump(args)), self.manifest.code_digest, self._lock_digest, config, VERSION)
        output_type = _return_type(spec.handler)
        rows = self.journal.attempts(self.run_id, key)
        last = rows[-1] if rows else None
        if self.verify:
            return await self._verify(spec, last, args, output_type)
        if last is None and spec.scope == "workflow" and self.journal.run(self.run_id)["parent_run_id"] is None:
            last = self._reuse(spec, key, prints)
        while True:
            if last and last["state"] == "SUCCEEDED":
                if last["fingerprint"] not in (None, prints):
                    raise Refused(f"step {id}: the input changed after a resume")
                self.emit(None, "CACHED", "step output", id)
                return output_type.validate_python(json.loads(last["output"]))
            dirty = last is not None and last["state"] == "FAILED_DIRTY" and any(
                call["state"] == "UNKNOWN" for call in self.journal.calls(last["attempt_id"]))
            if last is None or (last["state"].startswith("FAILED") and not dirty):
                if last and last["attempt_no"] > spec.retries:
                    raise StepFailed(f"step {id}: {last['error']}")
                extra = {"trace": json.dumps([["vars", json.dumps(self.clean(self.vars))], ["flow", self.flow_key]])} if self.parent else {}
                last = self._insert(id, key, (last["attempt_no"] if last else 0) + 1, "RUNNING", fingerprint=prints, **extra)
            ctx = StepRun(self, last, self._layers(spec))
            task = asyncio.current_task()
            outer = self.shared.attempts.get(task)
            self.shared.attempts[task] = ctx
            try:
                return await self._attempt(ctx, spec, args, output_type)
            except StepFailed as error:
                if isinstance(error.__cause__, Refused) or last["attempt_no"] > spec.retries or self.shared.closing or _lost():
                    raise
                if spec.backoff_s:
                    wait = min(spec.backoff_s * 2 ** (last["attempt_no"] - 1), MAX_BACKOFF_S)
                    self.emit(None, "RETRY", f"after {wait:g} s", id)
                    await asyncio.sleep(wait)
                last = self.journal.attempts(self.run_id, key)[-1]
            finally:
                if outer:
                    self.shared.attempts[task] = outer
                else:
                    del self.shared.attempts[task]

    def _parents(self) -> list[Json]:
        return [self.parent.manifest.manifest_digest, *self.parent._parents()] if self.parent else []

    def _insert(self, step_id: str, key: str, number: int, state: AttemptState, **cols: Any) -> Row:
        attempt_id = f"attempt-{secrets.token_hex(8)}"
        self.journal.set_attempt(attempt_id, self.epoch, None, state, run_id=self.run_id, step_id=step_id, step_key=key,
                                 attempt_no=number, **cols)
        return next(row for row in self.journal.attempts(self.run_id, key) if row["attempt_id"] == attempt_id)

    def _reuse(self, spec: StepSpec, key: str, prints: str) -> Row | None:
        """Find a successful attempt of a different run with the same K, F, and T."""
        for row in self.journal.finished_elsewhere(self.run_id, key, prints):
            steered = any(name.startswith(("steer:", "output:")) for name, _ in json.loads(row["trace"] or "[]"))
            asked = any(json.loads(call["request"])["connection"] == IN_FLOW for call in self.journal.calls(row["pinned_from"] or row["attempt_id"]))
            if not steered and not asked and stale_trace(row, self.base) is None:  # a directive, an approval, and an output of another step are for one run
                return self.pin(self.prefix + spec.id, key, row, prints)
        return None

    def pin(self, step_id: str, key: str, source: Row, prints: str | None = None) -> Row:
        """Copy the output of an attempt of a different run."""
        return self._insert(step_id, key, 1, "SUCCEEDED", fingerprint=prints, trace=source["trace"],
                            output=source["output"], pinned_from=source["pinned_from"] or source["attempt_id"])

    async def _attempt(self, ctx: StepRun, spec: StepSpec, args: Sequence[Any], output_type: TypeAdapter[Any]) -> Any:
        attempt_id, state = ctx.attempt["attempt_id"], ctx.attempt["state"]
        if state == "ABORTING":
            await self._abort(ctx, StepFailed(ctx.attempt["error"]))
        if state != "RUNNING":
            self.journal.set_attempt(attempt_id, self.epoch, state, "RUNNING")
            ctx.attempt["state"] = "RUNNING"
        try:
            if reason := await ctx.fire("step.before", "", ctx.attempt["step_id"], {"args": self.clean(dump(args))}):
                raise ctx._refuse(reason)
            result = await spec.handler(ctx, *args)
            await ctx.settle()
            output = self.clean(output_type.dump_python(result, mode="json"))
            await ctx.fire("step.after", "", ctx.attempt["step_id"], {"output": output})
            value = output_type.validate_python(output)
            self.journal.set_attempt(attempt_id, self.epoch, "RUNNING", "SUCCEEDED", output=json.dumps(output, ensure_ascii=False))
            return value
        except Suspend as pause:
            ctx.closed = pause
            await ctx.drain()
            self.journal.set_attempt(attempt_id, self.epoch, "RUNNING", "SUSPENDED")
            raise
        except (asyncio.CancelledError, AdmissionClosed) as error:
            if isinstance(error, AdmissionClosed):
                if error.args == ("pause",):
                    self.shared.paused = True
                else:
                    self.shared.stop = "kill"
            if self.shared.stop is None and _lost():
                await self._abort(ctx, StepFailed(LOST))
            if self.shared.stop is None and (self.shared.paused or self.shared.closing == "suspend"):
                ctx.closed = Suspend()
                await ctx.drain()
                self.journal.set_attempt(attempt_id, self.epoch, "RUNNING", "SUSPENDED")
                raise ctx.closed from error
            if self.shared.stop is None and self.shared.closing is None:  # Ctrl-C: the run stays resumable
                raise
            await self._abort(ctx, error)
        except Exception as error:
            await self._abort(ctx, error)

    async def _abort(self, ctx: StepRun, error: BaseException) -> None:
        """Close admission, cancel, wait for sent calls, and undo. Always raise. A pause waits for the end of this."""
        task = asyncio.current_task()
        assert task
        self.shared.aborting.add(task)
        try:
            await self._close(ctx, error)
        finally:
            self.shared.aborting.discard(task)

    def _message(self, error: BaseException) -> str:
        """The redacted text of an error for the journal. Of a value with a wrong form, only the names of the fields: the value can be private."""
        if isinstance(error, ValidationError):
            wrong = error.errors(include_url=False, include_input=False, include_context=False)
            text = "; ".join(f"{'.'.join(map(str, item['loc'])) or 'value'}: {item['msg']}" for item in wrong[:5])
        else:
            text = str(error) if error.args else ""
        return self.shared.redactor.redact(f"{type(error).__name__}: {text}" if text else self.shared.stop or type(error).__name__)[:2000]

    async def _close(self, ctx: StepRun, error: BaseException) -> None:
        attempt_id = ctx.attempt["attempt_id"]
        message = self._message(error)
        ctx.closed = Refused("the step stopped")
        if ctx.attempt["state"] != "ABORTING":
            self.journal.set_attempt(attempt_id, self.epoch, ctx.attempt["state"], "ABORTING", error=message)
        ctx.cancel()
        await ctx.drain()
        await ctx.repeat_unknown()
        if ctx.open_calls("UNKNOWN"):
            self.journal.set_attempt(attempt_id, self.epoch, "ABORTING", "FAILED_DIRTY")
            raise NeedsOperator(message) from error
        applied = [call for call in self.journal.run_calls(self.run_id, ["APPLIED", "UNDOING"])
                   if call["attempt_id"] == attempt_id and call["undo_handler"]]
        if self.shared.stop == "kill":
            self.journal.set_attempt(attempt_id, self.epoch, "ABORTING", "FAILED_DIRTY" if applied else "FAILED_CLEAN")
            raise Stopped(self.shared.stop) from error
        try:
            for call in applied:
                await self.undo(call)
        except (UndoFailed, NeedsOperator):
            self.journal.set_attempt(attempt_id, self.epoch, "ABORTING", "FAILED_DIRTY")
            raise
        self.journal.set_attempt(attempt_id, self.epoch, "ABORTING", "FAILED_CLEAN")
        if self.shared.stop:
            raise Stopped(self.shared.stop) from error
        raise StepFailed(f"step {ctx.attempt['step_id']}: {message}") from error

    async def _verify(self, spec: StepSpec, row: Row | None, args: Sequence[Any], output_type: TypeAdapter[Any]) -> Any:
        if row is None or row["state"] != "SUCCEEDED":
            raise self.diverge(f"step {spec.id} has no successful attempt")
        if row["pinned_from"]:
            return output_type.validate_python(json.loads(row["output"]))
        ctx = StepRun(self, row, self._layers(spec))
        output = self.clean(output_type.dump_python(await spec.handler(ctx, *args), mode="json"))
        if len(ctx.rows) != ctx.next_ordinal:
            raise self.diverge(f"step {spec.id} made {ctx.next_ordinal} calls; the journal has {len(ctx.rows)}")
        if output != json.loads(row["output"]):
            raise self.diverge(f"step {spec.id} returned a different output")
        return output_type.validate_python(output)

    # Undo.

    async def undo(self, call: Row) -> None:
        """Execute the named undo handler of one applied call under the current policy."""
        source = next((row for row in self.journal.attempts(self.run_id) if row["attempt_id"] == call["attempt_id"]), None)
        owner, local = self.owner(call["undo_handler"], source)
        if owner is not self:
            await owner.undo(call)
            return
        name, call_id = call["undo_handler"], call["call_id"]
        if call["state"] != "UNDOING":
            self.journal.set_call(call_id, self.epoch, call["state"], "UNDOING")
        key = step_key(self.run_id, self.flow_id, UNDO + name, call_id)
        rows = self.journal.attempts(self.run_id, key)
        last = rows[-1] if rows else None
        if last and last["state"].startswith("FAILED") and not any(
                child["state"] == "UNKNOWN" for child in self.journal.calls(last["attempt_id"])):
            last = self._insert(UNDO + name, key, last["attempt_no"] + 1, "RUNNING")
        last = last or self._insert(UNDO + name, key, 1, "RUNNING")
        if last["state"] != "SUCCEEDED":
            ctx = StepRun(self, last, self.layers, undoing=True)
            ctx.approved = self.journal.approved(call_id)
            if last["state"] != "RUNNING":
                self.journal.set_attempt(last["attempt_id"], self.epoch, last["state"], "RUNNING")
            try:
                if local not in self.workflow.undos:
                    raise Refused(f"undo handler {name} is not registered")
                await self.workflow.undos[local](ctx, json.loads(call["undo_data"] or "null"))
                await ctx.settle()
            except Exception as error:
                message = self.shared.redactor.redact(f"undo {name}: {error}")
                await ctx.drain()
                ctx.cancel()
                unknown = bool(ctx.open_calls("UNKNOWN"))
                self.journal.set_attempt(last["attempt_id"], self.epoch, "RUNNING",
                                         "FAILED_DIRTY" if unknown else "FAILED_CLEAN", error=message)
                self.journal.set_call(call_id, self.epoch, "UNDOING", "UNDO_FAILED")
                self.emit(None, "UNDO_FAILED", message, call["step_id"])
                raise (NeedsOperator if unknown else UndoFailed)(message) from error
            self.journal.set_attempt(last["attempt_id"], self.epoch, "RUNNING", "SUCCEEDED")
        self.journal.set_call(call_id, self.epoch, "UNDOING", "UNDONE")
        self.emit(None, "UNDONE", f"{name} for {call_id}", call["step_id"])

    # The run.

    async def _stop_open_attempts(self) -> None:
        """The run was killed while no process owned it. Close it without the execution of user code."""
        self.shared.stop = "kill"
        for attempt in self.journal.attempts(self.run_id):
            if attempt["state"] in ("RUNNING", "SUSPENDED", "ABORTING", "FAILED_DIRTY") and not attempt["step_id"].startswith(UNDO):
                flow, _ = self.owner(attempt["step_id"], attempt)
                ctx = StepRun(flow, attempt, flow.layers)
                if attempt["state"] != "FAILED_DIRTY" or ctx.open_calls("UNKNOWN"):
                    await flow._abort(ctx, Stopped("kill"))
        raise Stopped("kill")

    async def _main(self) -> Any:
        token = self.workflow.engine.set(self)
        try:
            return await self._steps()
        finally:
            self.workflow.engine.reset(token)

    async def _steps(self) -> Any:
        if self.workflow.entry:
            if self.manifest.routes:
                raise RunError("routes need a workflow without @wf.main")
            context = SimpleNamespace(run_id=self.run_id, vars=self.vars, config=self.config, subflow=self.subflow)
            return await self.workflow.entry(context)
        order = list(self.workflow.steps)
        if problems := routes.problems(self.manifest.routes, order):
            raise RunError(problems[0])
        return await self._walk(order[0] if order else None)

    # Parallel branches of a route: V01_CONTRACT.md section 3.10, rule 5.

    async def _walk(self, name: str | None, exit: str | None = None) -> Any:
        """Execute the steps from 'name' to the end, or to the join of the branch."""
        table, order, result = self.manifest.routes, list(self.workflow.steps), None
        while name:
            result = await self.step(self.workflow.steps[name], ())
            output = self.clean(dump(result))
            route = routes.match(table, name, output)
            name = routes.next_step(table, name, output, order, exit)
            if route and not isinstance(route.to, str):
                result = await self._fan_out(route, name or exit or routes.END)
        return result

    async def _fan_out(self, route: routes.RouteTable, exit: str) -> dict[str, Json]:
        """Execute the branches. Return the output of each branch that counts, by its first step.

        The journal alone tells which branch was first. Thus a resume and a replay select the same branch.
        """
        branches = [Branch(target, BRANCH.get()) for target in route.to]
        won = self._first(branches, exit) if route.join == "any" else None
        if won is None:
            tasks = {asyncio.create_task(self._branch(branch, exit)): branch for branch in branches}
            if route.join == "all" and self.verify:
                return dict(zip(route.to, await asyncio.gather(*tasks)))
            await self._race(tasks, route.join == "any")
            if route.join == "all":
                return {branch.target: self.clean(dump(task.result())) for task, branch in tasks.items()}
            won = self._first(branches, exit)
        if won is None:
            raise self.diverge(f"no branch of the route from {route.from_} succeeded")
        if self.verify:
            await asyncio.create_task(self._branch(won, exit))
        for branch in branches:
            if branch is not won:
                await self._close_branch(branch, exit)
        return {won.target: self._recorded(won.target, exit)[1]}

    async def _branch(self, branch: Branch, exit: str) -> Any:
        BRANCH.set(branch)  # each branch is a task, thus it has its own context
        return await self._walk(None if branch.target == routes.END else branch.target, exit)

    async def _race(self, tasks: "dict[asyncio.Task[Any], Branch]", first: bool) -> None:
        """Wait for all branches, or for the first one that succeeds. Then close the others.

        With 'first', a branch that fails or suspends does not stop the others. A stop or an unknown effect ends the race at once.
        """
        pending, done = set(tasks), set[asyncio.Task[Any]]()
        failed: BaseException | None = None
        suspended: BaseException | None = None
        while pending and not (done if first else failed):
            finished, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in finished:
                error = asyncio.CancelledError() if task.cancelled() else task.exception()
                if error is None:
                    done.add(task)
                elif isinstance(error, StepFailed):
                    failed = failed or error
                elif isinstance(error, Suspend):
                    suspended = suspended or error
                else:
                    raise error
            if suspended and not first and not failed:
                raise suspended  # the run suspends the other branches
        if first and not done:
            raise suspended or failed or asyncio.CancelledError()
        await self._lose([branch for task, branch in tasks.items() if task not in done], pending)
        if failed and not first:
            raise failed

    def _stop(self, task: "asyncio.Task[Any]") -> None:
        """Cancel a step one time: a second cancel would stop the wait or the undo.

        In Python 3.12, cancelling() is also true after a TaskGroup of the step failed. Then the next request, or the end of the step, stops it.
        """
        if task in self.shared.aborting:
            return
        if not task.cancelling():
            task.cancel()
        elif (ctx := self.shared.attempts.get(task)) and ctx.closed is None:
            ctx.closed = asyncio.CancelledError()

    async def _lose(self, branches: "list[Branch]", waiting: "set[asyncio.Task[Any]]") -> None:
        """Cancel the steps of these branches, undo them, and wait for the end of that."""
        running = set(waiting)
        for branch in branches:
            branch.lost = True
            running |= branch.tasks
        for task in [task for branch in branches for task in branch.tasks]:
            self._stop(task)
        if running:
            await asyncio.wait(running)
        for task in running:
            error = None if task.cancelled() else task.exception()
            if error and not isinstance(error, (Exception, Suspend)):  # an unknown effect, an undo that failed, or a stop
                raise error

    def _recorded(self, name: str | None, exit: str) -> tuple[bool, Json]:
        """True and the output, if the journal has each step of the branch with success."""
        table, order, output = self.manifest.routes, list(self.workflow.steps), None
        name = None if name == routes.END else name
        while name:
            rows = self.journal.attempts(self.run_id, self._key(self.workflow.steps[name]))
            if not rows or rows[-1]["state"] != "SUCCEEDED":
                return False, None
            output = json.loads(rows[-1]["output"])
            route = routes.match(table, name, output)
            name = routes.next_step(table, name, output, order, exit)
            if route and not isinstance(route.to, str):
                inner = {target: self._recorded(target, name or exit) for target in route.to}
                complete = {target: value for target, (finished, value) in inner.items() if finished}
                if len(complete) < (1 if route.join == "any" else len(inner)):
                    return False, None
                output = dict([next(iter(complete.items()))]) if route.join == "any" else complete
        return True, output

    def _first(self, branches: Sequence[Branch], exit: str) -> Branch | None:
        """If two branches succeeded at the same time, the order in the route decides."""
        return next((branch for branch in branches if self._recorded(branch.target, exit)[0]), None)

    async def _close_branch(self, branch: Branch, exit: str) -> None:
        """Undo the steps of a branch that is not first and that are still open: a suspended step, or a step from before a crash."""
        keys = {self._key(self.workflow.steps[name]) for name in routes.members(self.manifest.routes, branch.target, exit)}
        self.shared.visited |= keys
        for attempt in [] if self.verify else self.journal.attempts(self.run_id):
            if attempt["step_key"] in keys and attempt["state"] in ("RUNNING", "SUSPENDED", "ABORTING", "FAILED_DIRTY"):
                ctx = StepRun(self, attempt, self._layers(self.workflow.steps[attempt["step_id"].removeprefix(self.prefix)]))
                if attempt["state"] != "FAILED_DIRTY" or ctx.open_calls("UNKNOWN"):
                    with contextlib.suppress(StepFailed):
                        await self._abort(ctx, StepFailed(LOST))

    def _hook_context(self) -> StepRun | None:
        """The attempt that keeps the results of the run.start and run.end hooks."""
        if not any(hook.on in ("run.start", "run.end") for _, hook in self.hooks):
            return None
        key = step_key(self.run_id, self.flow_id, HOOK, 0)
        rows = self.journal.attempts(self.run_id, key)
        return StepRun(self, rows[-1] if rows else self._insert(HOOK, key, 1, "RUNNING"), self.layers)

    async def _start(self) -> Any:
        ctx = self._hook_context()
        if ctx and (reason := await ctx.fire("run.start", "", self.manifest.name, {"vars": dict(self.vars)})):
            raise Refused(reason)
        return await self._main()

    async def _end(self, state: str) -> None:
        ctx = self._hook_context()
        if ctx and ctx.attempt["state"] == "RUNNING":
            await ctx.fire("run.end", "", self.manifest.name, {"state": state})
            self.journal.set_attempt(ctx.attempt["attempt_id"], self.epoch, "RUNNING", "SUCCEEDED", output="null")

    async def _watch(self, target: "asyncio.Task[Any]") -> None:
        """Poll runs.control. shortcut: a step that blocks the event loop also blocks this poll."""
        deadline = time.monotonic() + self._budget.get("max_seconds", float("inf"))
        shared = self.shared
        while not shared.stop:
            control = self.journal.run(self.run_id)["control"]
            if control == "kill":
                shared.stop = "kill"
            elif time.monotonic() > deadline:
                shared.stop = "budget max_seconds is spent"
            elif control == "pause" and not shared.aborting and not shared.paused:
                shared.paused = True
                target.cancel()
            if shared.stop:
                target.cancel()
                return
            await asyncio.sleep(POLL_S)

    @contextlib.asynccontextmanager
    async def _events(self) -> AsyncIterator[None]:
        """Send the journal events of this run to the sinks. Wait for the last event."""
        finished = asyncio.Event()
        tasks = [asyncio.create_task(self._follow(name, sink, finished)) for name, sink in self._sinks.items()]
        try:
            yield
        finally:
            finished.set()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _follow(self, name: str, sink: EventSink, finished: asyncio.Event) -> None:
        cursor = self.journal.cursor(self.run_id, name)
        seq = int(cursor.read_text(encoding="utf-8")) if cursor.exists() else 0
        last = False
        while not last:
            last = finished.is_set()
            for row in self.journal.events(self.run_id, seq):
                payload = {key: value for key, value in row.items() if key not in ("seq", "type")}
                try:
                    await asyncio.wait_for(sink.emit(row["seq"], row["type"], payload), SINK_S)
                except Exception as error:  # a sink cannot change the run
                    self.emit(None, "WARNING", f"events {name} stopped: {type(error).__name__}: {error}")
                    return
                seq = row["seq"]
                cursor.write_text(str(seq), encoding="utf-8")
            if not last:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(finished.wait(), POLL_S)

    async def execute(self) -> RunState:
        async with self._events():
            return await self._execute()

    async def rollback(self) -> RunState:
        async with self._events():
            return await self._rollback()

    async def _execute(self) -> RunState:
        """Run the workflow from its start. The journal supplies the completed work. The run state is RUNNING."""
        for call in self.journal.run_calls(self.run_id, ["DISPATCHED"]):
            self.journal.set_call(call["call_id"], self.epoch, "DISPATCHED", "UNKNOWN")
        final: RunState
        cols: Row = {}
        killed = self.journal.run(self.run_id)["control"] == "kill"
        task = asyncio.create_task(self._stop_open_attempts() if killed else self._start())
        watcher = asyncio.create_task(self._watch(task))
        try:
            cols["output"] = json.dumps(self.clean(dump(await task)), ensure_ascii=False)
            final = "SUCCEEDED"
        except Suspend:
            final = "PAUSED" if self.shared.paused else "WAITING_APPROVAL"
        except NeedsOperator as error:
            final, self.error = "NEEDS_OPERATOR", error
        except UndoFailed as error:
            final, self.error = "ROLLBACK_FAILED", error
        except asyncio.CancelledError as error:
            if self.shared.stop is None and not self.shared.paused:
                raise
            final, self.error = ("FAILED", error) if self.shared.stop else ("PAUSED", None)
        except (Stopped, AdmissionClosed, Exception) as error:
            final, self.error = "FAILED", error
        finally:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
        final = await self._finish_steps(final)
        if final != "SUCCEEDED":
            cols = {}
        if final in ("SUCCEEDED", "FAILED") and not self.shared.stop:
            await self._end(final)
        if self.error and final != "PAUSED":  # it can come from outside a step, thus no attempt has it
            cols["error"] = self._message(self.error)
        self.journal.set_run(self.run_id, self.epoch, "RUNNING", final, **cols)
        return final

    async def _finish_steps(self, final: RunState) -> RunState:
        """Close the parallel steps that still execute, before the run gets its final state.

        A step that suspends the run suspends the others. A failure undoes the others.
        """
        self.shared.closing = "suspend" if final in ("WAITING_APPROVAL", "PAUSED", "NEEDS_OPERATOR") else "abort"
        tasks = list(self.shared.steps)
        for task in tasks:
            self._stop(task)
        if tasks:
            await asyncio.wait(tasks)
        for task in tasks:
            error = None if task.cancelled() else task.exception()
            if isinstance(error, NeedsOperator):
                return self._fail("NEEDS_OPERATOR", error)
            if isinstance(error, UndoFailed) and final != "NEEDS_OPERATOR":
                final = self._fail("ROLLBACK_FAILED", error)
        return final

    def _fail(self, state: RunState, error: BaseException) -> RunState:
        self.error = error
        return state

    async def verify_run(self) -> str | None:
        """Return None if the code makes the journaled requests, else the first difference."""
        run = self.journal.run(self.run_id)
        try:
            output = self.clean(dump(await self._main()))
            missed = [row["step_id"] for row in self.journal.attempts(self.run_id)
                      if row["step_key"] not in self.shared.visited and not row["step_id"].startswith(INTERNAL)]
            if missed:
                self.diverge(f"step {missed[0]} did not run")
            elif output != json.loads(run["output"] or "null"):
                self.diverge("the run returned a different output")
        except Exception as error:
            self.diverge(f"{type(error).__name__}: {error}")
        return self.shared.divergence

    async def _rollback(self) -> RunState:
        """Undo the applied calls of the run in descending applied_seq."""
        state: RunState = self.journal.run(self.run_id)["state"]
        for call in self.journal.run_calls(self.run_id, ["DISPATCHED"]):
            self.journal.set_call(call["call_id"], self.epoch, "DISPATCHED", "UNKNOWN")
        unknown = [call for call in self.journal.run_calls(self.run_id, ["UNKNOWN"])
                   if call["risk"] == "mutate" and not call["step_id"].startswith(UNDO)]
        if unknown:
            if state != "NEEDS_OPERATOR":
                self.journal.set_run(self.run_id, self.epoch, state, "NEEDS_OPERATOR")
            self.error = NeedsOperator(f"{unknown[0]['call_id']} has an unknown effect. Use 'unop resume' first")
            return "NEEDS_OPERATOR"
        if state != "ROLLING_BACK":
            self.journal.set_run(self.run_id, self.epoch, state, "ROLLING_BACK")
        for attempt in self.journal.attempts(self.run_id):
            if attempt["state"] in ("RUNNING", "SUSPENDED", "ABORTING") and not attempt["step_id"].startswith(UNDO):
                StepRun(self, attempt, self.layers).cancel()
                if attempt["state"] != "ABORTING":
                    self.journal.set_attempt(attempt["attempt_id"], self.epoch, attempt["state"], "ABORTING", error="rollback")
                self.journal.set_attempt(attempt["attempt_id"], self.epoch, "ABORTING", "FAILED_CLEAN")
        final: RunState = "ROLLED_BACK"
        for call in self.journal.run_calls(self.run_id, ["APPLIED", "UNDOING", "UNDO_FAILED"]):
            if call["risk"] != "mutate" or call["step_id"].startswith(UNDO):
                continue
            if call["undo_handler"] is None:
                self.emit(None, "IRREVERSIBLE", call["call_id"], call["step_id"])
                continue
            try:
                await self.undo(call)
            except UndoFailed as error:
                final, self.error = "ROLLBACK_FAILED", error
                break
            except NeedsOperator as error:
                final, self.error = "NEEDS_OPERATOR", error
                break
        self.journal.set_run(self.run_id, self.epoch, "ROLLING_BACK", final)
        return final


def _return_type(handler: Handler) -> TypeAdapter[Any]:
    """The return annotation gives the output type. A live step and a cached step return the same value."""
    try:
        hint = get_type_hints(handler).get("return", Any)
    except NameError:
        hint = Any
    return TypeAdapter(hint)


def load_runner(manifest: Manifest, layers: Sequence[policy.Layer]) -> AgentRunner | None:
    name = manifest.data.get("runner")
    if name is None:
        return None
    if name == "mock":
        return MockAgentRunner()
    runner: AgentRunner = plugins.start("runner", str(name), layers)
    return runner


def stale_trace(attempt: Row, root: Path) -> str | None:
    """Return the name of the first context file that changed after the attempt."""
    for name, value in json.loads(attempt["trace"] or "[]"):
        if name.startswith("file:"):
            path = root / name.removeprefix("file:")
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != value:
                return str(name)
    return None


def stale_component(journal: Journal, run_id: str, manifest: Manifest) -> str | None:
    """Compare F and T of a completed run with the current files. Do not execute code."""
    run = journal.run(run_id)
    if run["state"] != "SUCCEEDED":
        return "state"
    if run["code_digest"] != manifest.code_digest:
        return "code"
    if run["manifest_digest"] != manifest.manifest_digest:
        return "config"
    environment = json.loads(run["input"])
    if environment["lock"] != lock_digest(manifest):
        return "lock"
    if environment["unop"] != VERSION:
        return "unop"
    traces = (stale_trace(row, manifest.workflow_path.parent) for row in journal.attempts(run_id))
    return next((name for name in traces if name), None)


def stale_step(journal: Journal, run_id: str, component: str) -> str | None:
    """The first step that a fork must run again: the step that read the changed file, the step that failed, or the first step."""
    rows = [row for row in journal.attempts(run_id) if not row["step_id"].startswith(INTERNAL)]
    changed = [row for row in rows if (component in dict(json.loads(row["trace"] or "[]")) if component.startswith("file:") else
                                       component == "state" and row["state"] != "SUCCEEDED")]
    return next((str(row["step_id"]) for row in changed or rows), None)


def new_run_id() -> str:
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}"


def create_run(journal: Journal, manifest: Manifest, parent_run_id: str | None = None,
               variables: Mapping[str, Json] | None = None, run_id: str | None = None, executor: str | None = None) -> tuple[str, int]:
    run_id = run_id or new_run_id()
    settings: dict[str, Json] = {"lock": lock_digest(manifest), "unop": VERSION}
    settings |= ({"vars": dict(variables)} if variables else {}) | ({"executor": executor} if executor else {})
    epoch = journal.create_run(
        run_id, workflow_id=manifest.name, workflow_path=str(manifest.workflow_path), code_digest=manifest.code_digest,
        config_digest=digest("config", manifest.data), manifest_digest=manifest.manifest_digest,  # type: ignore[arg-type]
        input=settings,
        parent_run_id=parent_run_id)
    return run_id, epoch


def pins(journal: Journal, parent: str, step_id: str) -> list[Row]:
    """Return the successful attempts of the parent run before step_id."""
    rows = [row for row in journal.attempts(parent) if not row["step_id"].startswith(INTERNAL)]
    first = next((index for index, row in enumerate(rows) if row["step_id"] == step_id), None)
    if first is None:
        raise RunError(f"run {parent} has no step {step_id}")
    selected = [row for row in rows[:first] if row["state"] == "SUCCEEDED"]
    for row in selected:
        if any(call["state"] in ("UNDOING", "UNDONE", "UNDO_FAILED") for call in journal.calls(row["attempt_id"])):
            raise RunError(f"step {row['step_id']} was rolled back. Fork from that step or from an earlier step")
    return selected


def pin_keys(engine: Engine, rows: Sequence[Row]) -> list[tuple[str, str, Row]]:
    """The arguments of engine.pin for the parent outputs, with the keys that the new run will compute. Call it before the run exists: it can fail."""
    seen: Counter[tuple[str, str]] = Counter()
    found = []
    for row in rows:
        flow, local = engine.owner(row["step_id"], row)
        spec = flow.workflow.steps.get(local)
        if spec is None:
            raise RunError(f"the workflow has no step {row['step_id']}")
        flow_key = dict(json.loads(row["trace"] or "[]")).get("flow", flow.flow_key)
        scope = engine.run_id if spec.scope == "run" else flow_key
        key = step_key(scope, flow_key, spec.id, seen[flow_key, spec.id] if spec.key is None else spec.key)
        seen[flow_key, spec.id] += 1
        found.append((row["step_id"], key, row))
    return found
