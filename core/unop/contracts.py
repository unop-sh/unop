"""v0.1 contracts. The source of truth is arch/V01_CONTRACT.md section 6. A test rejects drift."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, BinaryIO, Literal, NamedTuple, Protocol

type Json = None | bool | int | float | str | list[Json] | dict[str, Json]
type Risk = Literal["read", "mutate"]
type Handler = Callable[..., Awaitable[Any]]
type RunState = Literal[
    "RUNNING", "WAITING_APPROVAL", "PAUSED", "NEEDS_OPERATOR", "SUCCEEDED",
    "FAILED", "ROLLING_BACK", "ROLLED_BACK", "ROLLBACK_FAILED",
]
type AttemptState = Literal["RUNNING", "SUSPENDED", "ABORTING", "SUCCEEDED", "FAILED_CLEAN", "FAILED_DIRTY"]
type CallState = Literal[
    "PLANNED", "WAITING_APPROVAL", "DENIED", "CANCELLED", "DISPATCHED",
    "APPLIED", "FAILED", "UNKNOWN", "UNDOING", "UNDONE", "UNDO_FAILED",
]

class RunnerCapabilities(NamedTuple):
    structured_outputs: Literal["strict", "best_effort", "none"]
    code_mode: bool
    mid_step_resume: Literal["native", "restart_step"]

class RunnerSpec(NamedTuple):
    adapter: str; version: str; model: str; settings: Mapping[str, Json]; capabilities: RunnerCapabilities

class Request(NamedTuple):
    connection: str; op: str; target: str; args: Mapping[str, Json]; secret_ref: str | None = None

class Response(NamedTuple):
    call_id: str; effect: Literal["applied", "none", "unknown"]; status: int | None; body: Json

class ToolSpec(NamedTuple):
    name: str; schema: Mapping[str, Json]; risk: Risk; undo: str | None; irreversible: bool = False

class ToolCall(NamedTuple):
    id: str; tool: str; args: Mapping[str, Json]; caller: Literal["direct", "program"] = "direct"

class AgentRequest(NamedTuple):
    prompt: str; context: Sequence[str]; output_type: type; tools: Sequence[ToolSpec]; spec: RunnerSpec; steers: Sequence[str] = ()

class AgentDone(NamedTuple):
    output: Any; reported_model: str; usage: Mapping[str, int]

class AgentSuspended(NamedTuple):
    continuation: bytes; pending: Sequence[ToolCall]

class Action(NamedTuple):
    digest: str; run_id: str; step_id: str; request: Request; undo: str | None; expires_at: int

type Invoke = Callable[[ToolCall], Awaitable[Json]]

type Dispatch = Callable[[Mapping[str, Json]], Awaitable[Mapping[str, Json]]]

class BlockedRequest(Exception):
    """The driver refused the request before it had an effect."""

class Scope(NamedTuple):
    workflow: str; run_id: str; step_id: str

class AgentRunner(Protocol):
    def spec(self, model: str | None) -> RunnerSpec: ...
    async def start(self, req: AgentRequest, invoke: Invoke) -> AgentDone | AgentSuspended: ...
    async def resume(self, req: AgentRequest, continuation: bytes, decisions: Mapping[str, bool], invoke: Invoke) -> AgentDone | AgentSuspended: ...

class ConnectionDriver(Protocol):
    idempotent: bool
    def canonicalize(self, raw: Request) -> Request: ...
    def classify(self, req: Request) -> Risk: ...
    async def send(self, req: Request, secret: str | None, external_key: str, timeout_s: float) -> Response: ...

class ConnectionOperations(Protocol):
    """Optional for a ConnectionDriver: all its operations. 'unop check' refuses a different one."""
    operations: Sequence[str]

class SecretProvider(Protocol):
    def resolve(self, ref: str, *, origin: str) -> str: ...

class ApprovalDriver(Protocol):
    async def ask(self, action: Action) -> bool | None: ...

class ApprovalReceipt(Protocol):
    """Optional for an ApprovalDriver: one line of evidence for the decision about exactly this digest, without a secret."""
    def receipt(self, digest: str) -> str | None: ...

class ApprovalPrincipal(Protocol):
    """Optional for an ApprovalDriver: who answered for this digest. For the digest "", who would answer, if that is known before the question."""
    def principal(self, digest: str) -> str | None: ...

class ApprovalVotes(Protocol):
    """Optional for an ApprovalDriver of several gates."""
    async def vote(self, action: Action, granted: bool, *, gate: str | None, principal: str) -> bool | None:
        """Record the answer of one gate. Return the result of all gates, or None if it is open."""
    async def status(self, action: Action) -> Mapping[str, Json]:
        """rule, progress, result, votes, and open, for a page. It asks nobody."""
    def explain(self) -> str:
        """The rule in words."""

class EventSink(Protocol):
    async def emit(self, seq: int, event_type: str, payload: Mapping[str, Json]) -> None: ...

class SessionDriver(Protocol):
    async def hydrate(self, scope: Scope, req: AgentRequest) -> tuple[str, Sequence[str]]: ...
    async def dehydrate(self, scope: Scope, req: AgentRequest, output: Json) -> None: ...

class ToolProvider(Protocol):
    async def tools(self) -> Sequence[ToolSpec]: ...
    async def call(self, name: str, args: Mapping[str, Json], external_key: str) -> Json: ...

class TriggerDriver(Protocol):
    async def listen(self, dispatch: Dispatch) -> None: ...

class Rule(NamedTuple):
    """paths are regular expressions for a file that the step read. Empty: the rule is always in the context."""
    name: str; text: str; paths: Sequence[str]

class Skill(NamedTuple):
    """An empty description: the agent does not see the skill. Only the author can select it."""
    name: str; description: str; body: str; root: Path

class AgentDef(NamedTuple):
    """tools=None: no restriction. Empty: no tools."""
    name: str; description: str; body: str; tools: Sequence[str] | None; model: str | None

class FolderHook(NamedTuple):
    """tools is a regular expression for the tool name. prepare changes the event into the stdin object and the environment variables of the format."""
    on: str; tools: str | None; command: str | list[str]; timeout_s: int; source: str
    prepare: Callable[[Mapping[str, Json], Path], tuple[Json, Mapping[str, str]]]

class AgentFolder(NamedTuple):
    """files: each file that the reader used, relative to the root, with its sha256. unused: one sentence for each item without an effect."""
    instructions: Sequence[str] = ()
    rules: Sequence[Rule] = ()
    skills: Mapping[str, Skill] = {}
    agents: Mapping[str, AgentDef] = {}
    commands: Mapping[str, Callable[[str], str]] = {}
    hooks: Sequence[FolderHook] = ()
    mcp: Mapping[str, Mapping[str, Any]] = {}
    files: Mapping[str, str] = {}
    unused: Sequence[str] = ()

class FolderError(Exception):
    """An agent folder is not valid, or it is not safe to use."""

class FolderReader(Protocol):
    """Reads files only. It never executes their content, and each file that has an effect is in files."""
    def read(self, root: Path, dirs: Sequence[str]) -> AgentFolder: ...

class Box(NamedTuple):
    """visible is read-only, except hidden. outputs is writable. package is the directory of unop. All paths stay the same inside."""
    name: str; arguments: Sequence[str]; visible: Sequence[Path]; hidden: Sequence[Path]; outputs: Path; package: Path

class Executor(Protocol):
    """start gives the command that runs Python with box.arguments, without network, and connects its stdin and stdout."""
    def start(self, box: Box) -> Sequence[str]: ...
    def stop(self, box: Box) -> Sequence[str] | None: ...

type JobState = Literal["READY", "LEASED", "WAITING", "DONE", "REFUSED"]

class Job(NamedTuple):
    """One run that a worker does. claim is new for each claim: only its owner can renew or finish. run_state is None before the first start."""
    run_id: str; workflow: str; vars: Mapping[str, Json]; claim: int; run_state: RunState | None

class JournalStore(Protocol):
    """The rules of unop.journal.Journal: one transaction and one event for each write, a compare-and-swap of the epoch and of the old state, and append-only events."""
    actor: str | None
    connection: Any
    def close(self) -> None: ...
    def create_run(self, run_id: str, *, workflow_id: str, code_digest: str, config_digest: str, manifest_digest: str, input: Json = None, parent_run_id: str | None = None, workflow_path: str = "") -> int: ...
    def acquire(self, run_id: str) -> int: ...
    def set_run(self, run_id: str, epoch: int, old: RunState, new: RunState, **cols: Any) -> None: ...
    def set_attempt(self, attempt_id: str, epoch: int, old: AttemptState | None, new: AttemptState, **cols: Any) -> None: ...
    def set_call(self, call_id: str, epoch: int, old: CallState | None, new: CallState, **cols: Any) -> None: ...
    def decide(self, approval_id: str, granted: bool, actor: str) -> bool: ...
    def set_control(self, run_id: str, control: Literal["none", "pause", "kill"]) -> None: ...
    def steer(self, run_id: str, message: str, actor: str) -> str: ...
    def halt(self) -> int: ...
    def rearm(self) -> None: ...
    def run(self, run_id: str) -> dict[str, Any]: ...
    def events(self, run_id: str, after: int) -> list[dict[str, Any]]: ...

class WorkQueue(Protocol):
    """Give each job to one worker. A lease that ends gives the job to a different worker."""
    def put(self, run_id: str, workflow: str, vars: Mapping[str, Json]) -> None: ...
    def claim(self, worker: str, lease_s: float) -> Job | None: ...
    def renew(self, job: Job, lease_s: float) -> bool: ...
    def finish(self, job: Job, state: JobState, note: str = "") -> bool: ...
    def jobs(self, limit: int) -> Sequence[Mapping[str, Json]]: ...

class StorageDriver(Protocol):
    """directory is the .runtime directory of the workspace."""
    def journal(self, directory: Path) -> JournalStore: ...
    def queue(self, directory: Path) -> WorkQueue: ...

class Compressor(Protocol):
    """suffix is the end of a file name, such as ".zst". The close of the new stream writes the last bytes and does not close file."""
    suffix: str
    def open(self, file: BinaryIO, mode: Literal["rb", "wb"]) -> BinaryIO: ...

class ArchiveSink(Protocol):
    """Copy one archive file to its storage and return its address. A second call with the same name must not change the first copy."""
    def put(self, file: Path) -> str: ...

class ToolContext(Protocol):
    call_id: str
    def record_undo(self, data: Json) -> None: ...

class StepContext(Protocol):
    run_id: str; vars: Mapping[str, Json]; config: Mapping[str, Json]; agent: Any
    async def request(self, connection: str, op: str, path: str, *, undo: str | None = None, irreversible: bool = False, **args: Json) -> Response: ...
    async def approve(self, reason: str, *, driver: str | None = None) -> bool: ...
    def record_undo(self, call_id: str, data: Json) -> None: ...
    def read(self, path: str) -> bytes: ...
    def now(self) -> float: ...
    def output(self, step: str) -> Json: ...
    def output_path(self, name: str) -> Path: ...

class MainContext(Protocol):
    run_id: str; vars: Mapping[str, Json]; config: Mapping[str, Json]
    def subflow(self, name: str, /, **variables: Json) -> Awaitable[Any]: ...
