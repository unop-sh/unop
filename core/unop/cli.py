"""Command-line interface. Exit codes: 0 success, 1 failure, 75 approval needed or paused, 77 acceptance needed, 127 wrong program name."""

import argparse
import asyncio
import contextlib
import difflib
import functools
import io
import json
import os
import re
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import webbrowser
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import ballot, docs, dryrun, install, isolate, plan, policy, retention, runtime, schema, storage, system, term, verify
from .blobs import BlobError, codec
from .contracts import Json, RunState, TriggerDriver
from .defaults import oauth
from .defaults.approval import added_driver, confirm
from .defaults.secrets import LocalSecretProvider, Redactor
from .execution import NO_REPEAT, CallUnknown, Refused
from .hooks import CLI
from .journal import Halted, Journal, OwnershipLost, Row, RunLocked, UnsupportedFilesystem
from .manifest import Manifest, ManifestError, load, webhook
from .plugins import PluginError, start
from .runtime import Engine, RunError

RUNTIME = Path(".runtime")
SUSPENDED, UNACCEPTED = 75, 77
MAX_STEER = 4000
FOLLOW_S = 0.3
ENDED = ("SUCCEEDED", "FAILED", "ROLLED_BACK")
SKILLS = docs.SKILLS
ERRORS = (dryrun.DryRunRefused, isolate.Gone, Halted, LookupError, ManifestError, OwnershipLost, PluginError, policy.PolicyError, Refused, RunError, RunLocked,
          UnsupportedFilesystem, storage.StorageError, retention.RetentionError, BlobError)

class NotAccepted(Exception):
    """The operator did not accept this version of the workflow."""


def _run_id(text: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}", text):  # it is also the name of a file
        raise argparse.ArgumentTypeError("use letters, digits, and -")
    return text


def _name(text: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._@+|:='/-]{0,600}", text):  # no space and no "(": the text cannot look like the system user
        raise argparse.ArgumentTypeError("use letters, digits, and . _ - / @ + | : = '")
    return text


def _user() -> str:
    """The actor of a decision. The system user is always present, because --as is a claim of the caller."""
    return Journal.actor or system.user()


def build_parser(prog: str = "unop") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, epilog=f"'{prog} NAME' also starts the program unop-NAME of an installed plugin.")
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name: str, help: str, *positional: str, json: bool = False) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=help, description=help)
        for argument in positional:
            command.add_argument(argument)
        if json:
            command.add_argument("--json", action="store_true", help="print one JSON object: run_id, state, trace")
        return command

    run = add("run", "Run a workflow. Exit 75: approval needed. Exit 77: acceptance needed.", "workflow", json=True)
    run.add_argument("--var", action="append", default=[], metavar="NAME=VALUE", help="set one ctx.vars value")
    run.add_argument("--vars", metavar="FILE", help="set ctx.vars values from a JSON file, or from stdin with -")
    run.add_argument("--run-id", type=_run_id, metavar="ID", help="use this ID for the new run, for a program that starts runs. An ID can be used one time only")
    run.add_argument("--dry-run", action="store_true", help="send nothing: print the policy, the approvals, and the steps. Use a temporary journal")
    run.add_argument("--fixtures", metavar="FILE", help="answers for --dry-run. See 'unop docs cli'")
    run.add_argument("--isolate", action="store_true", help="run the workflow code without network and secrets, in the box of an executor plugin")
    add("listen", "Start a run for each event of the manifest trigger. Stop with Ctrl-C.", "workflow")
    check = add("check", "Print the Authority & Flow Plan. Do not execute user code.", "workflow", json=True)
    check.add_argument("--accept", action="store_true", help="also ask to accept this version, without a run")
    check.add_argument("--isolate", action="store_true", help="accept this version for isolated runs only")
    init = commands.add_parser("init", help="Create a workflow and a commented config.toml. With NAME.py, create that one file, and the fixtures of its template.")
    init.add_argument("name", nargs="?")
    init.add_argument("--template", default="minimal", metavar="NAME", help="start from this template. Default: minimal")
    init.add_argument("--list-templates", action="store_true", help="list the templates. With --json, as a JSON array")
    init.add_argument("--json", action="store_true", help=argparse.SUPPRESS)
    init.add_argument("--minimal", action="store_true", help="omit the option comments in config.toml")
    approve = add("approve", "Record a decision. Do not run the workflow.", "approval_id")
    approve.add_argument("--gate", metavar="NAME", help="answer only this gate of a composed approval, for example fido2. The gate asks for its proof. Default: the gate terminal")
    approve.add_argument(
        "--deny", action="store_true")
    add("resume", "Continue a suspended or crashed run.", "run_id", json=True).add_argument(
        "--settle", action="append", default=[], metavar="CALL_ID=applied|failed",
        help="you looked at the target system: record what a call did that unop cannot repeat")
    replay = add("replay", "Replay a run from the journal.", "run_id", json=True)
    replay.add_argument("--mode", choices=["cached", "verify", "fork"], default="cached")
    replay.add_argument("--from", dest="from_step", metavar="STEP", help="first live step for fork")
    add("rollback", "Undo the applied calls of a run in descending applied_seq.", "run_id", json=True)
    kill = add("kill", "Close admission for a run. Do not undo.")
    kill.add_argument("run_id", nargs="?")
    kill.add_argument("--all", action="store_true", help="close all runs of this directory, and block new runs until 'unop rearm'")
    add("rearm", "Permit runs again after 'unop kill --all'. Start nothing.")
    add("pause", "Stop a run after its sent calls. 'unop resume' continues it.", "run_id")
    add("steer", "Give a directive to the next agent call of a run. It adds no authority.", "run_id", "message").epilog = (
        "message: the text, or - for stdin")
    for name in ("run", "resume", "replay", "rollback", "approve", "steer", "pause", "kill"):
        commands.choices[name].add_argument("--as", dest="actor", type=_name, metavar="NAME", help="also record this name as the actor, for a server that signs in persons")
    runs = add("runs", "List the newest runs of this directory.")
    runs.add_argument("--limit", type=int, default=20, metavar="N", help="maximum number of runs. Default: 20")
    runs.add_argument("--json", action="store_true", help="print one JSON array")
    logs = add("logs", "Print the journal events of a run in seq order.", "run_id")
    logs.add_argument("-f", "--follow", action="store_true", help="wait for new events until the run is SUCCEEDED, FAILED, or ROLLED_BACK")
    logs.add_argument("--jsonl", action="store_true", help="print one JSON object for each line")
    logs.add_argument("--after", type=int, default=0, metavar="SEQ", help="start after this seq")
    for name in ("run", "resume", "rollback", "logs"):
        commands.choices[name].add_argument("-v", "--verbose", action="store_true", help="on a terminal, print the complete addresses and IDs, as in a pipe")
    checked = commands.add_parser("verify-log", help="Compare the journal of this directory with the hash chain of its events. Change nothing.")
    checked.add_argument("run_id", nargs="?", help="one run. Default: all runs, also those in the archives of this directory")
    _journal_parser(commands.add_parser("journal", help="Archive finished runs, and delete old runs. The defaults are in [retention] of the operator policy."))
    plugin = commands.add_parser("plugin", help="Install plugins from Git: list, add SOURCE, update NAME, remove NAME.")
    plugin.add_argument("action", choices=["list", "add", "update", "remove"])
    plugin.add_argument("name", nargs="?", help="Git URL, or path of a Git repository, for add. Else the plugin name")
    plugin.add_argument("--ref", help="branch, tag, or commit for add")
    plugin.add_argument("--yes", action="store_true", help="do not ask")
    _oauth_parser(commands.add_parser("oauth", help="Log in with OAuth 2.0 for secret_ref = \"oauth://PROFILE\": presets, login, status, revoke."))
    add("alias", "Make a second program name, and print the cli_name line for the operator policy. With that line, only this name starts the command line, and"
        " other names end with 'command not found' (exit 127). This is a check of the name, not an access control.", "name").add_argument(
        "--dir", type=Path, metavar="BIN_DIR", help="an existing directory for the name. Default: the directory of the program unop")
    commands.add_parser("docs", help="Print a cheat sheet, or the README of an installed plugin. Without a topic, list them.").add_argument("topic", nargs="?")
    commands.add_parser("schema", help="Print a live JSON Schema.").add_argument(
        "topic", nargs="?", choices=list(schema.MODELS), default="config")
    skills = commands.add_parser("skills", help="List the built-in skills, print one, or install all of them for an AI assistant.")
    skills.add_argument("name", nargs="?", help="a skill to print, or the word install: copy all skills to .agents/skills of this directory")
    place = skills.add_mutually_exclusive_group()
    place.add_argument("--global", dest="everywhere", action="store_true", help="with install: copy to ~/.agents/skills")
    place.add_argument("--dir", type=Path, metavar="PATH", help="with install: copy to this directory, for an assistant that reads a different one")
    skills.add_argument("--force", action="store_true", help="with install: replace skills that exist")
    return parser


def _journal_parser(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="action", required=True)
    archive = actions.add_parser("archive", help="Write the finished runs to one compressed NDJSON file. Delete nothing.")
    archive.add_argument("--compress", metavar="CODEC", help="gzip, xz, none, or a plugin compress:<CODEC>")
    place = archive.add_mutually_exclusive_group()
    place.add_argument("--out", type=Path, metavar="FILE", help="write this new file. Default: a new file in archive_dir, only with the runs that no archive has")
    place.add_argument("--stdout", action="store_true", help="write to standard output. The journal does not record this as an archive")
    prune = actions.add_parser("prune", help="Delete old finished runs from the journal. This cannot be undone: use 'unop journal archive' first.")
    prune.add_argument("--max-bytes", type=int, metavar="N", help="also delete the oldest finished runs until the journal and its blobs have at most N bytes")
    prune.add_argument("--keep-failed", action="store_true", help="do not delete runs with the state FAILED")
    prune.add_argument("--vacuum", action="store_true", help="also make the database file smaller. This needs free disk space of the same size")
    for action in (archive, prune):
        action.add_argument("--before", metavar="AGE|DATE", help="runs without an event since then: 90d, 12h, or 2026-01-31. Default: hot_days")


def _oauth_parser(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("presets", help="List the public addresses that --preset knows.")
    actions.add_parser("status", help="List the profiles, without tokens.")
    actions.add_parser("revoke", help="Delete the tokens of a profile. With a --revoke-url of the login, also tell the provider.").add_argument("profile")
    login = actions.add_parser("login", help="Log in with a browser. A second login keeps the earlier options.")
    login.add_argument("profile")
    login.add_argument("--preset", metavar="NAME", help="addresses and scopes of a provider. See: unop oauth presets")
    login.add_argument("--client-id", metavar="ID", help="ID of the application that you registered with the provider")
    login.add_argument("--client-secret-ref", metavar="REF", help="env://NAME or file:///path, if the provider needs a secret. Never the value")
    login.add_argument("--client-auth", choices=["post", "basic"], help="how to send the client secret. Default: post")
    login.add_argument("--scope", metavar="TEXT", help="scopes, with the separator of the provider")
    login.add_argument("--auth-url", metavar="URL")
    login.add_argument("--token-url", metavar="URL")
    login.add_argument("--revoke-url", metavar="URL")
    login.add_argument("--redirect", metavar="URL", help="registered callback, for example http://localhost:8765/callback. Default: 127.0.0.1 with a free port")
    login.add_argument("--origin", action="append", dest="origins", metavar="URL", help="send the token only to this origin. Repeat it for more origins")
    login.add_argument("--private-network", action="store_true", default=None, dest="allow_private_network", help="the provider has a private address")
    login.add_argument("--no-browser", action="store_true", help="print the address only")


def _say(text: str) -> None:
    tone = "bad" if text.startswith("unop: ") else "warn" if text.startswith("warning: ") else None
    print(term.paint(text, tone, sys.stderr) if tone else text, file=sys.stderr)


def _escaped(text: str) -> str:
    """json.dumps escapes terminal control characters from remote text."""
    return json.dumps(text, ensure_ascii=False)[1:-1]


def _print_trace(row: Row) -> None:
    print(f"  {term.mark(row['status'], 12)} {row['step']:<20} {_escaped(row['detail'])}", flush=True)


def _layers(manifest: Manifest, operator: Sequence[policy.Layer]) -> list[policy.Layer]:
    """Operator files, the accepted manifest, config.toml, and the inline manifest."""
    for item in manifest.tree():
        if problem := policy.invalid(runtime.authored(item)):
            raise ManifestError(problem)
    return [*operator, policy.accepted_layer(operator, manifest.data), *runtime.authored(manifest)]


def _operator() -> Sequence[policy.Layer]:
    return policy.load_operator_layers(policy.operator_policy_paths())


def _authorize(manifest: Manifest, executor: str | None = None, skip: Sequence[str] = ("trigger",), *, accept: bool = False) -> list[policy.Layer]:
    """Return the policy layers. Without an operator rule, the operator must accept the exact code first. accept: a version with a disabled plugin can get an acceptance, but no run."""
    operator = _operator()
    layers = _layers(manifest, operator)
    if problem := policy.invalid(layers):
        raise policy.PolicyError(problem)
    if not accept and (refused := plan.refused(manifest, layers, *skip)):
        raise PluginError(refused[0])
    if executor:
        isolate.refuse_host_code(manifest, operator)
    acceptance = policy.Acceptance(manifest.workflow_path, manifest.manifest_digest, manifest.code_digest, executor is not None)
    used = {key: [name for item in manifest.tree() for name in item.data.get(key) or ()]  # type: ignore[union-attr]
            for key in ("connections", "tools", "plugins")}
    remote = webhook(manifest) is not None  # an operator rule for a connection does not permit a start from the network
    if (remote or not policy.covered(operator, used)) and not policy.is_accepted(acceptance):
        _say(term.fold(plan.render(plan.build(manifest, layers)), sys.stderr))
        if not confirm(f"\nThis code runs in the box of {executor}. It can use only the connections and tools of this plan. Accept this version?" if executor
                       else "\nThis code gets your full user rights. Accept this version?"):
            missing = [f"{key}.{name}" for key, names in used.items() for name in names
                       if not any(name in (layer.data.get(key) or ()) for layer in operator)]  # type: ignore[operator]
            raise NotAccepted(f"Nothing more is necessary. A different way for many workflows: an operator adds rules for {', '.join(dict.fromkeys(missing))} to {policy.operator_policy_paths()[0]}"
                              if missing and not remote else "")
        policy.accept(acceptance)
    return layers


def _trace(error: BaseException) -> str:
    """The traceback without the lines of unop itself, if a line of other code remains."""
    trace: traceback.TracebackException | None = traceback.TracebackException.from_exception(error)
    text, own = trace, str(Path(__file__).parent)
    while trace:
        trace.stack = traceback.StackSummary.from_list([frame for frame in trace.stack if not frame.filename.startswith(own)] or trace.stack)
        trace = trace.__cause__ or trace.__context__
    return "".join(text.format()) if text else ""


class Session:
    """One command that works on one run."""

    def __init__(self, as_json: bool, dry: dryrun.DryRun | None = None, isolated: bool = False, verbose: bool = True) -> None:
        self.json = as_json
        self.trail = None if as_json or verbose or not term.Trail.wanted() else term.Trail()
        self.dry = dry
        self.isolated = isolated

    @functools.cached_property
    def journal(self) -> Journal:
        """Opened at its first use: a workflow that excludes the storage plugin must not import it."""
        return Journal(self.dry.folder / "runtime") if self.dry else storage.journal(RUNTIME)

    def close(self) -> None:
        if "journal" in self.__dict__:
            self.journal.close()

    def _executor(self, run: Row | None = None) -> str | None:
        """The executor of a new run, or the one that the run started with."""
        return isolate.choose(_operator(), self.isolated, json.loads(run["input"]).get("executor") if run else None)

    @contextlib.contextmanager
    def _workflow(self, manifest: Manifest, layers: Sequence[policy.Layer], executor: str | None, run_id: str) -> Iterator[runtime.Workflow]:
        """Load the code here, or in the box of the executor. The box ends with this context."""
        if executor is None:
            yield runtime.load_workflow(manifest)
            return
        base = self.dry.folder if self.dry else manifest.workflow_path.parent
        with isolate.Isolation(executor, layers, manifest, base, run_id, _say) as isolation:
            yield isolation.load(manifest)

    def _show(self, row: Row) -> None:
        if self.trail:
            self.trail.show(row["step"] or "-", row["status"], _escaped(row["detail"]))
        else:
            _print_trace(row)

    def engine(self, manifest: Manifest, layers: Sequence[policy.Layer], workflow: runtime.Workflow, run_id: str,
               epoch: int, verify: bool = False, variables: Mapping[str, Json] | None = None) -> Engine:
        """variables: only for a new run, which has no row in the journal yet."""
        if self.trail:
            print(flush=True)
        elif not self.json:
            print(f"\n  {term.head(f"{'STATUS':<12} {'STEP':<20} DETAIL")}", flush=True)
        return Engine(self.journal, manifest, layers, workflow, run_id, epoch, verify=verify, dry=self.dry, variables=variables,
                      on_trace=None if self.json else self._show)

    def report(self, run_id: str, trace: Sequence[Row], error: BaseException | None = None, clean: Any = str, hint: str = "", **extra: Any) -> int:
        """Print the result of the run and return the exit code."""
        run = self.journal.run(run_id)
        state: RunState = run["state"]
        result: dict[str, Any] = {"run_id": run_id, "state": state, "trace": list(trace)}
        if state == "SUCCEEDED":
            result["output"] = json.loads(run["output"] or "null")
        if state == "WAITING_APPROVAL":
            result["approvals"] = [{"approval_id": row["approval_id"], "step": row["step_id"], "undo": row["undo_handler"],
                                    "request": json.loads(row["request"])} for row in self.journal.pending_approvals(run_id)]
        if state in ("SUCCEEDED", "FAILED") and (unused := sum(not row["consumed_by"] for row in self.journal.steers(run_id))):
            _say(f"warning: no agent call came after {unused} steer directives")
        if error is not None:
            result["error"] = clean(f"{type(error).__name__}: {error}{hint}")
            cause = error.__cause__
            if cause is not None and not isinstance(cause, (Refused, CallUnknown)):
                _say(term.printable(clean(_trace(cause))))
        self.output(result | extra)
        return 0 if state in ("SUCCEEDED", "ROLLED_BACK") else SUSPENDED if state in ("WAITING_APPROVAL", "PAUSED") else 1

    def output(self, result: dict[str, Any]) -> None:
        if self.json:
            print(json.dumps(result, ensure_ascii=False), file=sys.__stdout__)
            return
        print()
        for key, value in result.items():
            if key == "approvals":
                for row in value:
                    print(f"  approval   {row['step']}: {json.dumps(row['request'])}")
            elif key not in ("trace", "steps"):
                text = term.printable(value) if isinstance(value, str) else json.dumps(value)  # an answer of a model or a server can have it
                text = term.mark(text) if key in ("state", "result") else text if self.trail is None else term.fold(f"  {key:<10} {text}")[13:]
                print(f"  {term.paint(f'{key:<10}', 'dim')} {text}")
        if not self.dry and (command := self._next(result)):
            term.next_step(command)

    def _next(self, result: dict[str, Any]) -> str | None:
        """The command that continues this result."""
        run_id, state = result["run_id"], result["state"]
        if result.get("result") == "STALE":
            if state not in ENDED:
                return f"{policy.program()} resume {run_id}"
            return f"{policy.program()} replay {run_id} --mode fork --from {step}" if (step := runtime.stale_step(self.journal, run_id, result["component"])) else None
        if "result" in result:
            return None
        if state == "WAITING_APPROVAL":
            by_person = not policy.approval_drivers(policy.load_operator_layers(policy.operator_policy_paths()))
            name, ids = policy.program(), [row["approval_id"] for row in result["approvals"] if added_driver(row["request"]) is None]
            if not by_person:  # a composed approval can have the gate terminal
                ids = [id for id in ids if any(str(gate).partition("#")[0] == "terminal" for gate in (ballot.status(self.journal, id) or {}).get("open", ()))]
            if by_person or ids:
                return " && ".join([*(f"{name} approve {id}" for id in ids), f"{name} resume {run_id}"])
        if state == "NEEDS_OPERATOR" and NO_REPEAT in str(result.get("error")):  # a second resume would end here again
            calls = " ".join(f"--settle {row['call_id']}=applied" for row in self.journal.run_calls(run_id, ["UNKNOWN"]) if row["risk"] == "mutate")
            _say("Look at the target system: did the call have its effect? Write applied or failed.")
            return f"{policy.program()} resume {run_id} {calls}"
        if state == "NEEDS_OPERATOR" and (unknown := [row["call_id"] for row in self.journal.run_calls(run_id, ["UNKNOWN"]) if row["risk"] == "mutate"]):
            _say("A resume sends the request again with the same key. If the server gives no clear answer, look at the target system and write applied or failed:\n"
                 f"  {policy.program()} resume {run_id} {' '.join(f'--settle {id}=applied' for id in unknown)}")
        if state == "FAILED" and "unop rollback" not in str(result.get("error")) and (
                left := [row for row in self.journal.run_calls(run_id, ["APPLIED"]) if row["risk"] == "mutate" and row["undo_handler"]]):
            _say(f"{len(left)} changes of completed steps remain. This command undoes them:")
            return f"{policy.program()} rollback {run_id}"
        if state in ("WAITING_APPROVAL", "PAUSED", "NEEDS_OPERATOR", "ROLLBACK_FAILED"):
            return f"{policy.program()} resume {run_id}"
        return None

    def execute(self, engine: Engine) -> int:
        asyncio.run(engine.execute())
        return self.report(engine.run_id, engine.trace, engine.error, engine.clean)

    def run(self, path: Path, parent: str | None = None, from_step: str | None = None,
            variables: Mapping[str, Json] | None = None, run_id: str | None = None) -> int:
        manifest = load(path)
        executor = self._executor(self.journal.run(parent) if parent else None)
        layers = _authorize(manifest, executor)
        _ = self.journal  # before the code of the workflow, which can change the current directory
        run_id = run_id or runtime.new_run_id()
        guard = dryrun.guard(self.dry.folder) if self.dry else contextlib.nullcontext()  # after the acceptance: that is a file
        if executor:  # the guard refuses processes, thus the box starts first
            with self._workflow(manifest, layers, executor, run_id) as workflow, guard:
                return self._run(manifest, layers, workflow, run_id, executor, parent, from_step, variables)
        with guard, self._workflow(manifest, layers, None, run_id) as workflow:
            return self._run(manifest, layers, workflow, run_id, None, parent, from_step, variables)

    def _run(self, manifest: Manifest, layers: Sequence[policy.Layer], workflow: runtime.Workflow, run_id: str, executor: str | None,
             parent: str | None, from_step: str | None, variables: Mapping[str, Json] | None) -> int:
        pinned = runtime.pins(self.journal, parent, from_step) if parent and from_step else []
        if not self.dry and (runner := workflow.runner or runtime.load_runner(manifest, layers)):
            spec = runner.spec(manifest.data.get("model"))  # type: ignore[arg-type]
            for warning in _weak(spec.adapter, spec.capabilities):
                _say(f"warning: {warning}")
            if policy.requires_strict_outputs(layers) and spec.capabilities.structured_outputs != "strict":
                raise Refused(f"operator policy requires strict outputs from {spec.adapter}")
        engine = self.engine(manifest, layers, workflow, run_id, 0, variables=variables or {})  # first: a plugin that does not start leaves no run
        keys = runtime.pin_keys(engine, pinned)  # also first: the new code can have no such step
        _, engine.epoch = runtime.create_run(self.journal, manifest, parent, variables, run_id, executor)
        for pin in keys:
            engine.pin(*pin)
        if not self.dry:
            return self.execute(engine)
        asyncio.run(engine.execute())
        for key in self.dry.unused():
            _say(f"warning: no call used the fixture {key}")
        steps = [{"step": row["step_id"], "state": row["state"], "output": json.loads(row["output"] or "null")} for row in self.journal.attempts(run_id)]
        hint = f'. No fixture matches {", ".join(self.dry.empty)}, thus the answer was empty. Write the expected answer into the fixtures file (fixtures.json next to the workflow, or --fixtures FILE): {{{json.dumps(self.dry.empty[0])}: {{"body": {{...}}}}}}' if self.dry.empty else ""
        return self.report(run_id, engine.trace, engine.error, engine.clean, hint, dry_run=True, steps=steps)

    def resume(self, run_id: str, settle: Sequence[str] = ()) -> int:
        run = self.journal.run(run_id)
        if run["state"] in ("SUCCEEDED", "FAILED", "ROLLED_BACK"):
            if run["state"] == "FAILED":
                step = runtime.stale_step(self.journal, run_id, "state") or "STEP"
                _say(f"A failed run is at its end and cannot resume. To start again at the step that failed, correct the cause and use:\n  {policy.program()} replay {run_id} --mode fork --from {step}")
            return self.report(run_id, [])
        self.journal.check_halt()
        manifest = load(Path(run["workflow_path"]))
        environment = {"lock": runtime.lock_digest(manifest), "unop": runtime.VERSION}
        stored = {key: value for key, value in json.loads(run["input"]).items() if key not in ("vars", "executor")}
        if (manifest.code_digest, manifest.manifest_digest, environment) != (run["code_digest"], run["manifest_digest"], stored):
            raise RunError("the workflow, its config, its lock file, or unop changed. Restore it, or use rollback or fork")
        executor = self._executor(run)
        layers = _authorize(manifest, executor)
        with self._workflow(manifest, layers, executor, run_id) as workflow:
            return self._resume(manifest, layers, workflow, run_id, settle)

    def _acquire(self, run_id: str) -> int:
        """Own the run. An approval, an undo, or an output that was changed in the journal must not have an effect."""
        epoch = self.journal.acquire(run_id)
        try:
            verify.check_journal(self.journal, run_id)
        except verify.LogError as error:
            raise RunError(f"the journal of run {run_id} was changed, and nothing was sent: {error}. See 'unop verify-log {run_id}'") from error
        return epoch

    def _settle(self, engine: Engine, settle: Sequence[str]) -> None:
        """Record what a person saw."""
        found = {row["call_id"]: row for row in self.journal.run_calls(engine.run_id, ["UNKNOWN"]) if row["risk"] == "mutate"}
        for item in settle:
            call_id, _, effect = item.partition("=")
            if effect not in ("applied", "failed") or call_id not in found:
                raise RunError(f"--settle needs CALL_ID=applied or CALL_ID=failed. Calls with an unknown effect: {', '.join(found) or 'none'}")
            row = found[call_id]
            if row["step_id"].startswith(runtime.UNDO) and effect == "applied":  # the undo handler always runs from its start
                raise RunError(f"{call_id} is a call of an undo. Only =failed is possible: the undo then runs again")
            self.journal.set_call(call_id, engine.epoch, "UNKNOWN", "APPLIED" if effect == "applied" else "FAILED", settled_by=_user())

    def _resume(self, manifest: Manifest, layers: Sequence[policy.Layer], workflow: runtime.Workflow, run_id: str, settle: Sequence[str]) -> int:
        epoch = self._acquire(run_id)
        engine = self.engine(manifest, layers, workflow, run_id, epoch)
        self._settle(engine, settle)
        state: RunState = self.journal.run(run_id)["state"]
        undoing = self.journal.run_calls(run_id, ["UNDOING", "UNDO_FAILED"])
        if state in ("ROLLING_BACK", "ROLLBACK_FAILED") or (state == "NEEDS_OPERATOR" and undoing):
            asyncio.run(engine.rollback())
            return self.report(run_id, engine.trace, engine.error, engine.clean)
        if state in ("SUCCEEDED", "FAILED", "ROLLED_BACK"):  # a different owner finished the run
            return self.report(run_id, [])
        self.journal.clear_pause(run_id)
        if state != "RUNNING":
            self.journal.set_run(run_id, epoch, state, "RUNNING")
        return self.execute(engine)

    def rollback(self, run_id: str) -> int:
        run = self.journal.run(run_id)
        if run["state"] == "ROLLED_BACK":
            return self.report(run_id, [])
        manifest = load(Path(run["workflow_path"]))
        executor = self._executor(run)
        layers = _authorize(manifest, executor)
        with self._workflow(manifest, layers, executor, run_id) as workflow:
            epoch = self._acquire(run_id)
            self.journal.set_control(run_id, "none")  # the operator started this command after a kill
            engine = self.engine(manifest, layers, workflow, run_id, epoch)
            asyncio.run(engine.rollback())
        return self.report(run_id, engine.trace, engine.error, engine.clean)

    def replay(self, run_id: str, mode: str, from_step: str | None) -> int:
        run = self.journal.run(run_id)
        path = Path(run["workflow_path"])
        if mode == "fork":
            if not from_step:
                raise RunError("fork needs --from STEP")
            return self.run(path, run_id, from_step, json.loads(run["input"]).get("vars"))
        manifest = load(path)
        result: dict[str, Any] = {"run_id": run_id, "state": run["state"], "trace": []}
        if mode == "cached":
            if component := runtime.stale_component(self.journal, run_id, manifest):
                self.output(result | {"result": "STALE", "component": component})
                return 1
            result["trace"] = [{"step": row["step_id"], "status": "CACHED", "detail": "step output"}
                               for row in self.journal.attempts(run_id)
                               if row["state"] == "SUCCEEDED" and not row["step_id"].startswith(runtime.INTERNAL)]
            if not self.json:
                for row in result["trace"]:
                    _print_trace(row)
            self.output(result | {"result": "HIT", "output": json.loads(run["output"])})
            return 0
        executor = self._executor(run)
        layers = _authorize(manifest, executor)
        with self._workflow(manifest, layers, executor, run_id) as workflow:
            engine = self.engine(manifest, layers, workflow, run_id, 0, verify=True)
            difference = asyncio.run(engine.verify_run())
        result["trace"] = engine.trace
        self.output(result | {"result": "DIVERGED", "component": difference} if difference else result | {"result": "MATCH"})
        return 1 if difference else 0


def _weak(adapter: str, capabilities: Any) -> list[str]:
    """One warning for each capability that the runner does not fully have."""
    found = []
    if capabilities.structured_outputs != "strict":
        found.append(f"runner {adapter}: structured_outputs = {capabilities.structured_outputs}. unop validates each output")
    if capabilities.mid_step_resume != "native":
        found.append(f"runner {adapter}: mid_step_resume = {capabilities.mid_step_resume}. A resume calls the model again")
    return found


def _check(path: Path, as_json: bool, accept: bool, isolated: bool) -> int:
    manifest = load(path)
    if accept:
        executor = isolate.choose(_operator(), isolated, None)
        _authorize(manifest, executor, accept=True)
        accepted = policy.is_accepted(policy.Acceptance(manifest.workflow_path, manifest.manifest_digest, manifest.code_digest, executor is not None))
        problems: Any = plan.build(manifest, _layers(manifest, _operator()))["problems"]
        if problems:
            print(("accepted" if accepted else "no acceptance is necessary") + ", but 'unop check' still finds problems. A run can fail there:\n" + "\n".join(f"  {term.visible(problem)}" for problem in problems))
        else:
            print("this version can run" + ("" if accepted else ". It needs no acceptance: the operator policy covers its connections, tools, and plugins"))
        return 0
    operator = policy.load_operator_layers(policy.operator_policy_paths())
    layers = _layers(manifest, operator)
    result: Any = plan.build(manifest, layers)
    try:
        if runner := runtime.load_runner(manifest, layers):
            result["warnings"] += _weak(str(manifest.data["runner"]), runner.spec(manifest.data.get("model")).capabilities)  # type: ignore[arg-type]
    except PluginError as error:
        if str(error) not in result["problems"]:
            result["problems"].append(str(error))
    print(json.dumps(result) if as_json else term.plan(term.fold(plan.render(result))))
    return 1 if result["problems"] else 0


def _variables(pairs: Sequence[str], file: str | None) -> dict[str, Json]:
    try:
        values = json.loads(sys.stdin.read() if file == "-" else Path(file).read_text(encoding="utf-8")) if file else {}
        return dict(values) | dict(pair.split("=", 1) for pair in pairs)
    except (OSError, TypeError, ValueError) as error:
        raise RunError(f"--vars needs a JSON object, and --var needs NAME=VALUE: {error}") from error


def _listen(path: Path) -> int:
    manifest = load(path)
    layers = _authorize(manifest, skip=())
    name = manifest.data.get("trigger")
    if not name:
        raise RunError("the manifest has no trigger")
    driver: TriggerDriver = start("trigger", str(name), layers)

    async def dispatch(payload: Mapping[str, Json]) -> Mapping[str, Json]:
        """Run in a new process: a changed workflow or plugin applies to the next run."""
        process = await asyncio.create_subprocess_exec(
            *CLI, "run", str(path), "--json", "--vars", "-",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        out, _ = await process.communicate(json.dumps({"event": dict(payload)}).encode())
        result: dict[str, Json] = json.loads(out) if out.strip() else {"state": "REFUSED"}
        _say(f"{result.get('run_id', '-')} {result['state']}")
        return result

    _say(f"listening: trigger {name}")
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(driver.listen(dispatch))
    return 0


def _approve(approval_id: str, granted: bool, gate: str | None) -> int:
    journal = _existing_journal()
    try:
        answer = ballot.decide(journal, approval_id, granted, principal=system.user(), actor=_user(), gate=gate)
    except ballot.DecisionError as error:
        raise RunError(str(error)) from None
    if answer is None:
        run = (journal.approval_action(approval_id) or {})["run_id"]
        print(f"recorded: {'approved' if granted else 'denied'} by {journal.votes(run, approval_id)[-1]['principal']}. The approval needs more answers: {policy.program()} resume {run}")
        return 0
    print("granted" if answer else "denied")
    run = (journal.approval_action(approval_id) or {})["run_id"]
    if journal.run(run)["state"] == "RUNNING":
        _say(f"the run still waits at this question in a different terminal or program. Answer it there too, or stop it there and use '{policy.program()} resume {run}'")
    return 0


def _plugin(action: str, name: str | None, ref: str | None, yes: bool) -> int:
    if action == "list":
        rows = [*install.listing(), *install.packages()]
        for row in rows:
            _say(f"warning: {row['name']}: {row['problem']}") if row["problem"] else None
        if rows:
            lines = plan.table([(row["name"], ", ".join(row["provides"]), row["source"] or "manual", (row["commit"] or "")[:12]) for row in rows], "")
            for row, line in zip(rows, lines.split("\n")):
                print(term.mark(line, state="FAILED" if row["problem"] else "SUCCEEDED"))
        return 0
    if not name:
        raise RunError(f"plugin {action} needs a source or a name")
    shown = install.parse(name, ref) if action == "add" else name  # refuses a credential before the question shows it
    question = {"add": f"{shown} gets your full user rights in each workflow that selects it. Install it?",
                "update": f"The new version of {name} gets your full user rights. Update it?",
                "remove": f"Delete the plugin directory {name}, also its local changes?"}[action]
    if not yes and not confirm(question):
        raise RunError("no change. Answer in a terminal, or use --yes")
    if action == "remove":
        install.remove(name)
        print(f"removed {name}")
    else:
        path = install.add(name, ref=ref) if action == "add" else install.update(name)
        print(f"installed {path} at commit {install.record(path)['commit']}")
    return 0


def _pause(run_id: str) -> int:
    journal = _existing_journal()
    if (state := journal.run(run_id)["state"]) != "RUNNING":
        raise RunError(f"run {run_id} is {state}, not RUNNING")
    journal.set_control(run_id, "pause")
    print(f"pause requested. '{policy.program()} resume' continues the run")
    return 0


def _steer(run_id: str, message: str) -> int:
    message = (sys.stdin.read(MAX_STEER + 1) if message == "-" else message).strip()
    if not message or len(message) > MAX_STEER:
        raise RunError(f"the message must have 1 to {MAX_STEER} characters")
    journal = _existing_journal()
    manifest = load(Path(journal.run(run_id)["workflow_path"]))
    print(journal.steer(run_id, _redactor(manifest).redact(message), _user()))
    _say("the next agent call of the run gets the directive")
    return 0


def _time(seconds: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(seconds))


def _runs(limit: int, as_json: bool) -> int:
    if limit < 1:
        raise RunError("--limit must be 1 or more")
    rows = _existing_journal().recent(limit)
    if as_json:
        print(json.dumps(rows, ensure_ascii=False))
        return 0
    print(f"{'RUN ID':<26} {term.head(f"{'STATE':<16} {'CREATED':<19} {'APPROVALS':<9} WORKFLOW")}")
    for row in rows:
        state = row["decision"] if row["decision"] and not row["pending_approvals"] else row["state"]  # nobody can decide now: a resume is next
        print(f"{row['run_id']:<26} {term.mark(state, 16)} {_time(row['created_at'])} {row['pending_approvals']:<9} {row['workflow_id']}")
    return 0


def _short(name: str, value: Json) -> str:
    """One argument of a request for a line of text. --jsonl has all of it."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return "" if value in (None, {}, [], "") else f"{name}={text if len(text) <= 80 else text[:79] + '…'}"


def _logs(run_id: str, follow: bool, as_jsonl: bool, after: int, verbose: bool) -> int:
    """Read the journal only: a run without its workflow file has logs too."""
    journal = _existing_journal()
    path = Path(journal.run(run_id)["workflow_path"])
    redactor = Redactor([])
    with contextlib.suppress(ManifestError, OSError):
        redactor = _redactor(load(path))  # the rows are redacted. This also removes a secret that the run did not know
    trail = None if verbose or not term.Trail.wanted() else term.Trail()
    reader = None
    if sys.platform != "win32":
        reader = select.poll()  # a closed reader must stop the wait, also if no event comes. On Windows, the next event stops it
        reader.register(sys.stdout, select.POLLHUP | select.POLLERR)
    while True:
        ended = journal.run(run_id)["state"] in ENDED  # before the events: the last event must not be lost
        for row in journal.events(run_id, after):
            after = row["seq"]
            row = redactor.clean(row)
            if as_jsonl:
                print(json.dumps(row, ensure_ascii=False), flush=True)
                continue
            request = row["request"]
            detail = [f"{request['op']} {request['target']}"] if request else []
            if request and row["type"].startswith("call.") and row.get("old") is None:  # one time for each call
                detail += [text for name, value in (request.get("args") or {}).items() if (text := _short(name, value))]
            detail += ["undo data recorded"] if row["type"] == "call.APPLIED" and row.get("old") == "APPLIED" else []
            detail += [f"{'approved' if row['granted'] else 'denied'} by {row['principal']} with {row['gate']}"] if row["type"] == "approval.vote" else []
            detail += [str(row[key]) for key in ("approval", "actor", "message") if row.get(key)]
            detail += [row["error"]] if row["error"] and row["type"].startswith(("attempt.", "run.")) else []
            text, at = _escaped("  ".join(detail)), _time(row["at"])
            if trail:
                trail.show(row["step"] or "-", row["type"], text, lead=f"{after:>6}  {at[11:]}", day=at[:10], pad=15)
                continue
            print(f"{after:>6}  {term.paint(at, 'dim')}  {term.mark(row['type'], 24, row['type'].rpartition('.')[2])} {row['step'] or '-':<20} "
                  f"{text}".rstrip(), flush=True)
        if ended or not follow:
            return 0
        time.sleep(FOLLOW_S)
        if reader and reader.poll(0):
            raise BrokenPipeError


def _redactor(manifest: Manifest) -> Redactor:
    """Know the env:// and file:// secrets of the connections. The run removes each other secret before it uses the text."""
    found = []
    for item in manifest.tree():
        for table in (item.data.get("connections") or {}).values():  # type: ignore[union-attr]
            if str(table.get("secret_ref")).startswith("oauth://"):  # type: ignore[union-attr]
                found += oauth.known(str(table["secret_ref"]).removeprefix("oauth://"))  # type: ignore[index, call-overload]
                continue
            with contextlib.suppress(LookupError, OSError, ValueError):
                secret = LocalSecretProvider().resolve(str(table.get("secret_ref")), origin="")  # type: ignore[union-attr]
                found += [secret, secret.partition(" ")[2]]
    return Redactor(found)


def _oauth(args: argparse.Namespace) -> int:
    match args.action:
        case "presets":
            if not (known := oauth.presets()):
                print("no presets. Install the package unop-oauth-presets, or give --auth-url and --token-url to 'unop oauth login'")
            for name, preset in known.items():
                print(f"{name}\n  auth_url  {preset['auth_url']}\n  token_url {preset['token_url']}\n  scopes    {preset['default_scopes'] or '-'}")
        case "status":
            print("\n".join(oauth.status()) or "no OAuth profiles")
        case "revoke":
            told = oauth.revoke(args.profile)
            print(f"deleted {args.profile}. " + ("The provider revoked the token" if told else "The provider was not told: revoke the access there too"))
        case _:
            def show(url: str) -> None:
                _say(f"Open this address in a browser of this computer:\n\n  {url}\n\nWaiting for the login. Stop with Ctrl-C.")
                if not args.no_browser:
                    webbrowser.open(url)

            given = {key: value for key in oauth.KEPT if (value := getattr(args, key, None)) is not None}
            if args.preset:
                given = oauth.preset(args.preset) | given
            record = oauth.login(args.profile, given, show)
            print(f'logged in. Use secret_ref = "oauth://{args.profile}"' + ("" if record.get("refresh_token") or record.get("expires_at") is None
                  else "\nThe provider gave no refresh token: log in again when the token expires"))
    return 0


def _init(target: str | None, template: str, minimal: bool) -> int:
    if target is None:
        raise RunError("give a name: unop init my-workflow, or unop init my_workflow.py")
    file = Path(target) if target.endswith(".py") else None
    name = Path(target).stem.replace("_", "-") if file else Path(target).name
    if not re.fullmatch(r"[a-z][a-z0-9]*(-[a-z0-9]+)*", name):
        raise RunError(f"{name!r} is not a correct name. Use small letters, digits, and - between them, such as {re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('0123456789-') or 'my-workflow'}")
    if template not in (known := docs.templates()):
        raise RunError(f"no template {template}. Available: {', '.join(known)}")
    source = known[template]
    text = (source / "workflow.py").read_text(encoding="utf-8").replace(f'# name = "{template}"', f'# name = "{name}"', 1)
    answers = source / "fixtures.json"
    parent = Path(target).parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise RunError(f"{parent}: {error.strerror}") from None
    if file:
        fixtures = file.with_suffix(".fixtures.json")
        if taken := next((path for path in (file, *([fixtures] if answers.exists() else [])) if path.exists()), None):
            raise RunError(f"{taken} exists")
        made = [file]
    else:
        directory = Path(target)
        file, fixtures = directory / "workflow.py", directory / "fixtures.json"
        try:
            directory.mkdir()
        except FileExistsError:
            raise RunError(f"{directory} exists") from None
        (directory / "config.toml").write_text(schema.config_toml(name, minimal=minimal), encoding="utf-8")
        (directory / "config.schema.json").write_text(json.dumps(schema.json_schema("config"), indent=2) + "\n", encoding="utf-8")
        made = [file, directory / "config.toml", directory / "config.schema.json"]
    file.write_text(text, encoding="utf-8")
    program, dry = policy.program(), ""
    if answers.exists():
        fixtures.write_bytes(answers.read_bytes())
        made.append(fixtures)
        dry = f"\nthen: {program} run {shlex.quote(str(file))} --dry-run --fixtures {shlex.quote(str(fixtures))}"
    print(f"created {', '.join(map(str, made))}\nnext: {program} check {shlex.quote(str(file))}{dry}")
    return 0


def _skills(name: str | None, everywhere: bool = False, directory: Path | None = None, force: bool = False) -> int:
    if name == "install":
        return _install_skills(directory.expanduser() if directory else (Path.home() if everywhere else Path()) / ".agents/skills", force)
    if everywhere or directory or force:
        raise RunError("--global, --dir, and --force need the word install")
    skills = docs.skills()
    if name is None:
        print("\n".join(skills))
        return 0
    if name not in skills:
        raise RunError(f"no skill {name}. Available: {', '.join(skills)}")
    print(skills[name].read_text(encoding="utf-8"), end="")
    return 0


def _install_skills(base: Path, force: bool) -> int:
    """Copy each skill to base/<name>/SKILL.md. A file that exists stays, unless force."""
    base, kept = base.absolute(), False
    print(f"skills in {base}")
    for name, source in docs.skills().items():
        if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name):
            raise RunError(f"{name!r} is not a correct name of a skill")
        file, text, state = base / name / "SKILL.md", source.read_bytes(), "installed"
        try:
            file.parent.mkdir(parents=True, exist_ok=True)
            if file.is_symlink() or file.exists():
                if file.is_file() and file.read_bytes() == text:
                    state = "up to date"
                elif force:
                    file.unlink()  # a link: replace the link, not the file that it names
                    file.write_bytes(text)
                    state = "replaced"
                else:
                    state, kept = "skipped: a different file exists", True
            else:
                file.write_bytes(text)
        except OSError as error:
            raise RunError(f"{file}: {error.strerror}") from None
        print(f"  {name}  {state}")
    if kept:
        print("--force replaces the skipped files")
    print(f"read one now: {policy.program()} skills unop-from-docs")
    if base == Path.cwd() / ".agents/skills":
        print("A workflow in this directory now also reads .agents, and must be accepted again. With agent_dirs = [] in its manifest, it does not")
    return 0


def _journal(args: argparse.Namespace) -> int:
    table, journal = retention.settings(), _existing_journal()
    try:
        before = retention.cutoff(args.before) if args.before else time.time() - table.hot_days * retention.DAY if table.hot_days else None
        if args.action == "prune":
            if args.max_bytes is not None and args.max_bytes < 1:
                raise RunError("--max-bytes must be 1 or more")
            given = args.before is not None or args.max_bytes is not None  # an option replaces both defaults: it must not delete more than it says
            limit = args.max_bytes or 0 if given else table.max_hot_bytes
            done = retention.prune(journal, None if given and args.before is None else before, limit, keep_failed=args.keep_failed, vacuum=args.vacuum)
            print(f"{len(done.runs)} runs deleted" + (f". {len(done.without_archive)} of them are in no archive" if done.without_archive else ""))
            if done.kept:
                _say(f"{done.kept} old finished runs stay: a process, a newer run, their parent run, or --keep-failed keeps them")
            return 0
        if args.compress:
            table = table.model_copy(update={"compression": args.compress})
        if args.stdout:
            ids = [row["run_id"] for row in retention.finished(journal, before)]
            retention.write(journal, ids, sys.stdout.buffer, codec(table.compression))
            sys.stdout.buffer.flush()
            _say(f"{len(ids)} runs written")
            return 0
        path, address, count = retention.archive(journal, Path(), table, before, args.out)
        print(f"{count} runs in {address}" if path else "no finished run needs an archive")
        return 0
    finally:
        journal.close()


def _verify_archives(journal: Journal, only: str | None) -> int:
    """Check each run in the archives of this computer. A run that prune deleted must have the end that the journal kept."""
    pruned = {row["run_id"]: dict(row) for row in journal.connection.execute("SELECT * FROM checkpoints WHERE pruned_at IS NOT NULL")}
    ends: dict[str, set[str]] = {}
    broken: set[str] = set()
    bad = 0
    for path in retention.files(retention.folder(Path(), retention.settings())):
        try:
            for value in retention.read(path):
                name = value["run"]["run_id"]
                if only not in (None, name):
                    continue
                try:
                    if value.get("redacted"):
                        ends.setdefault(name, set()).add(value["events"][-1]["row_hash"] or "")
                        print(f"-    {name}  in {path.name}: a secret was removed later, thus the hashes do not apply")
                        continue
                    ends.setdefault(name, set()).add(verify.check_record(value))
                    print(f"OK   {name}  {len(value['events'])} events in {path.name}")
                except (verify.LogError, KeyError, TypeError, ValueError, IndexError) as error:
                    bad += 1
                    broken.add(name)
                    print(f"BAD  {name}  in {path.name}: {error if isinstance(error, verify.LogError) else 'an event has a wrong form'}")
        except retention.RetentionError as error:
            bad += 1
            print(f"BAD  {error}")
    for name, row in pruned.items() if only is None else [(only, pruned[only])] if only in pruned else []:
        if name not in ends and name not in broken:
            print(f"-    {name}  deleted by prune, and not in an archive of this directory. Archive: {row['archive'] or 'none'}")
        elif name in ends and row["anchor_hash"] not in ends[name]:
            bad += 1
            print(f"BAD  {name}  the archive does not have the last event of the run")
    return bad


def _verify_log(run_id: str | None) -> int:
    journal, bad = _existing_journal(), 0
    hot = [row["run_id"] for row in journal.connection.execute("SELECT run_id FROM runs ORDER BY rowid DESC")]
    if run_id and run_id not in hot and journal.checkpoint(run_id) is None:
        journal.run(run_id)
    for name in [name for name in hot if run_id in (None, name)]:
        try:
            print(f"OK   {name}  {len(verify.check_journal(journal, name))} events")
        except (verify.LogError, KeyError, TypeError, ValueError) as error:
            bad += 1
            print(f"BAD  {name}  {error if isinstance(error, verify.LogError) else 'an event has a wrong form'}")
    for name in verify.lost(journal) if run_id is None else ():
        bad += 1
        print(f"BAD  {name}  the row of the run is missing, and its events are there")
    return 1 if bad + _verify_archives(journal, run_id) else 0


def _existing_journal() -> Journal:
    if not storage.exists(RUNTIME):
        raise RunError(f"no journal in {RUNTIME.resolve()}. Use the directory where you started the run")
    return storage.journal(RUNTIME)


def _dispatch(args: argparse.Namespace) -> int:
    name = getattr(args, "actor", None)
    Journal.actor = f"{name} ({system.user()})" if name else None
    match args.command:
        case "check":
            return _check(Path(args.workflow), args.json, args.accept, args.isolate)
        case "init":
            if args.list_templates:
                rows = [(name, docs.summary(path)) for name, path in docs.templates().items()]
                print(json.dumps([{"name": name, "summary": text} for name, text in rows], indent=2) if args.json else plan.table(rows, ""))
                return 0
            return _init(args.name, args.template, args.minimal)
        case "alias":
            return _alias(args.name, args.dir)
        case "docs":
            topics = docs.topics()
            if args.topic not in topics and args.topic:
                args.topic = args.topic.removeprefix("unop-")  # the name of the package
            if args.topic is not None and args.topic not in topics:
                near = difflib.get_close_matches(args.topic, topics, 3)
                raise RunError(f"no topic {args.topic}. " + (f"Did you mean {' or '.join(near)}? " if near else "") + f"Available: {', '.join(sorted(topics))}")
            print("\n".join(topics) + "\n" if args.topic is None else topics[args.topic], end="")
            return 0
        case "schema":
            print(json.dumps(schema.json_schema(args.topic), indent=2))
            return 0
        case "skills":
            return _skills(args.name, args.everywhere, args.dir, args.force)
        case "approve":
            return _approve(args.approval_id, not args.deny, args.gate)
        case "listen":
            return _listen(Path(args.workflow))
        case "kill":
            if args.all == bool(args.run_id):
                raise RunError("kill needs a run ID or --all")
            if args.all:
                print(f"{_existing_journal().halt()} runs closed. New runs are blocked. '{policy.program()} rearm' permits them again")
                return 0
            _existing_journal().set_control(args.run_id, "kill")
            print(f"kill requested. If no process owns the run, '{policy.program()} resume' closes it")
            return 0
        case "oauth":
            return _oauth(args)
        case "plugin":
            return _plugin(args.action, args.name, args.ref, args.yes)
        case "rearm":
            _existing_journal().rearm()
            print("new runs are permitted")
            return 0
        case "pause":
            return _pause(args.run_id)
        case "runs":
            return _runs(args.limit, args.json)
        case "journal":
            return _journal(args)
        case "verify-log":
            return _verify_log(args.run_id)
        case "logs":
            return _logs(args.run_id, args.follow, args.jsonl, args.after, args.verbose)
        case "steer":
            return _steer(args.run_id, args.message)
    if args.command != "run":
        _existing_journal().close()
    if args.command == "run" and (args.dry_run or args.fixtures):
        return _dry_run(args)
    session = Session(args.json, isolated=getattr(args, "isolate", False), verbose=getattr(args, "verbose", True))
    try:
        # With --json, stdout has one JSON object. The prints of the workflow go to stderr.
        with contextlib.redirect_stdout(sys.stderr) if args.json else contextlib.nullcontext():
            match args.command:
                case "run":
                    return session.run(Path(args.workflow), variables=_variables(args.var, args.vars), run_id=args.run_id)
                case "resume":
                    return session.resume(args.run_id, args.settle)
                case "rollback":
                    return session.rollback(args.run_id)
                case _:
                    return session.replay(args.run_id, args.mode, args.from_step)
    finally:
        session.close()


def _dry_run(args: argparse.Namespace) -> int:
    """Run with a temporary journal. Nothing is sent, and nothing stays."""
    if not args.dry_run:
        raise RunError("--fixtures needs --dry-run")
    variables = _variables(args.var, args.vars)
    with tempfile.TemporaryDirectory(prefix="unop-dry-") as folder:
        try:
            dry = dryrun.DryRun(Path(folder), dryrun.load(args.fixtures))
        except (OSError, ValueError) as error:
            raise RunError(f"--fixtures: {error}") from error
        session = Session(args.json, dry, args.isolate, args.verbose)
        try:
            with contextlib.redirect_stdout(sys.stderr) if args.json else contextlib.nullcontext():
                _say("dry run: nothing is sent, and each approval counts as given")
                return session.run(Path(args.workflow), variables=variables)
        finally:
            session.close()


def _subparsers(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    return {name: command for action in parser._actions if isinstance(action, argparse._SubParsersAction) for name, command in action.choices.items()}


def _commands(parser: argparse.ArgumentParser) -> set[str]:
    return set(_subparsers(parser))


def _alias(name: str, directory: Path | None) -> int:
    """Make a second name for the program unop. The operator writes the policy: this command does not."""
    if not re.fullmatch(schema.CLI_NAME, name):
        raise RunError("the name must have 1 to 64 letters, digits, - or _, and no - at its start")
    program, typed = _find("unop"), shutil.which("unop")
    if program is None:
        raise RunError("there is no program unop beside this Python or on PATH. Install the package unop first")
    real = os.path.realpath
    place = (directory or Path(typed if typed and real(typed) == real(program) else program).parent).absolute()
    link, other = place / (name + (".exe" if system.WINDOWS else "")), shutil.which(name)
    try:
        if system.WINDOWS:  # a link needs special rights there. The program finds its Python also as a copy
            if not (link.is_file() and link.read_bytes() == Path(program).read_bytes()):
                with link.open("xb") as file:
                    file.write(Path(program).read_bytes())
        elif not (link.is_symlink() and real(link) == real(program)):
            link.symlink_to(Path(program).absolute())
    except FileExistsError:
        raise RunError(f"{link} exists and is not a link to {program}. Nothing changed") from None
    except OSError as error:
        raise RunError(f"cannot make {link}: {error.strerror}") from error
    print(f"{link} starts unop. To permit only this name, add this line above the first [table] of {policy.operator_policy_paths()[0]}:\n\ncli_name = \"{name}\"")
    if not shutil.which(name):
        _say(f"warning: {place} is not in PATH. Add it, or type the full path")
    elif other and real(other) not in (real(link), real(program)):
        _say(f"warning: PATH also has a different program {name}: {other}")
    return 0


def _find(program: str) -> str | None:
    """A program beside this Python, or on PATH."""
    return shutil.which(program, path=os.pathsep.join([str(Path(sys.executable).parent), os.environ.get("PATH", "")]))


def _typed() -> str:
    """The name that started this process, without control characters. For 'python -m unop.cli' it is unop.cli."""
    name = "unop.cli" if __name__ == "__main__" else Path(sys.argv[0]).name
    return "".join(c for c in (re.sub(r"(?i)\.exe$", "", name) if system.WINDOWS else name) if c.isprintable())


def main(argv: Sequence[str] | None = None) -> int:
    if sys.platform == "win32":  # a pipe has a code page that cannot write each character
        for stream in (sys.stdout, sys.stderr):
            if isinstance(stream, io.TextIOWrapper):
                stream.reconfigure(encoding="utf-8")
    words = list(sys.argv[1:] if argv is None else argv)
    name = "unop"
    if argv is None:  # a typed command. A program that calls main() with arguments, also a child of unop, has no typed name
        layers: Sequence[policy.Layer] = ()
        with contextlib.suppress(policy.PolicyError, RuntimeError):  # not readable, or no home: each command that needs the policy reports it
            layers = _operator()
        try:
            if only := policy.cli_name(layers):
                name = only
                if os.path.normcase(typed := _typed()) != os.path.normcase(only):
                    print(f"{typed}: command not found", file=sys.stderr)
                    return 127
        except policy.PolicyError as error:
            _say(f"unop: {error}")
            return 1
    parser = build_parser(name)
    # 'unop NAME' starts the program unop-NAME of an installed plugin.
    if words and re.fullmatch(r"[a-z][a-z0-9-]*", words[0]) and words[0] not in _commands(parser) and (program := _find(f"unop-{words[0]}")):
        if sys.platform == "win32":  # execv returns to the shell before the new program ends
            return subprocess.run([program, *words[1:]]).returncode
        os.execv(program, [program, *words[1:]])
    args, unknown = parser.parse_known_args(words)
    if unknown:
        command = _subparsers(parser)[args.command]
        near = difflib.get_close_matches(unknown[0], command._option_string_actions, 1)
        command.error(f"unrecognized arguments: {' '.join(unknown)}" + (f". Did you mean {near[0]}?" if near else "" if unknown[0].startswith("-") else ". Put quotes around a text with spaces"))
    try:
        return _dispatch(args)
    except NotAccepted as error:
        words = [args.command, args.workflow if "workflow" in args else args.run_id]
        if args.command == "check":
            words += ["--accept"]
        if args.command == "replay":
            words += ["--mode", args.mode, *(["--from", args.from_step] if args.from_step else [])]
        for value in getattr(args, "var", ()):
            words += ["--var", value]
        if getattr(args, "vars", None) not in (None, "-"):  # stdin is not there a second time
            words += ["--vars", args.vars]
        if getattr(args, "isolate", False):
            words += ["--isolate"]
        if getattr(args, "dry_run", False):
            words += ["--dry-run", *(["--fixtures", args.fixtures] if args.fixtures else [])]
        _say("unop: the workflow is not accepted. To read the plan and accept this version, run this command in a terminal")
        _say(f"{term.paint('Next:', 'bold', sys.stderr)}\n  cd {shlex.quote(os.getcwd())} && {policy.program()} {shlex.join(words)}" + (f"\n{error}" if str(error) else ""))
        return UNACCEPTED
    except SyntaxError as error:  # in a workflow, or in a component of it
        _say(f"unop: {error.filename}, line {error.lineno}: {error.msg}. Correct the Python code there")
        return 1
    except ERRORS as error:
        # The modules write 'unop COMMAND' in their errors. A child keeps that text: unop-worker reads it.
        _say("unop: " + re.sub(rf"(?<![\w./-])unop(?= (?:{'|'.join(_commands(parser))})\b)", name, str(error)))
        return 1
    except KeyboardInterrupt:
        if args.command != "logs":
            raise
        return 130
    except BrokenPipeError:  # for example, 'unop logs RUN_ID | head'
        if args.command not in ("logs", "runs"):
            raise
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())  # no second error when Python closes stdout
        return 1


if __name__ == "__main__":
    sys.exit(main())
