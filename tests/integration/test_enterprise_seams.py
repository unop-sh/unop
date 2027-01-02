"""Live seams between packages: real servers on free ports, the real command line, a private HOME. Only the target API and the model are mocks.

The tests of each package prove the package alone. Each test here needs two or more packages.
"""

import hashlib
import hmac
import http.client
import http.server
import importlib
import json
import os
import re
import shutil
import signal
import socket
import socketserver
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from support import MockApi, Sandbox
from unop import system

UID = f"(uid:{os.getuid()})"
ROLES = ("viewer", "operator", "approver", "admin")
TOKENS = {role: f"token-of-{role}-0123456789-0123456789" for role in ROLES[:3]}  # the admin has the token of the server
USERS = "".join(f'[users.{role}]\ntoken_ref = "env://{role.upper()}"\nrole = "{role}"\n' for role in TOKENS)
HOOK_SECRET = "hook-s3cret-value"
ASK = '\n@wf.step("gate")\nasync def gate(ctx):\n    return {"event": ctx.vars.get("event"), "granted": await ctx.approve("Deploy?")}\n'


class Server:
    """A server program of the workspace."""

    def __init__(self, box: Sandbox, module: str, token: str) -> None:
        self.box, self.tokens = box, box.policy.with_name(f"{token}.token")
        env = box.env | {"HOOK_SECRET": HOOK_SECRET, **{role.upper(): value for role, value in TOKENS.items()}}
        self.process = subprocess.Popen([sys.executable, "-c", f"import sys; from {module} import main; sys.exit(main())", "--root", str(box.work), "--port", "0"],
                                        env=env, cwd=box.home, text=True, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
        assert self.process.stderr
        line = self.process.stderr.readline()
        found = re.search(r"http://127\.0\.0\.1:(\d+)/", line)
        assert found, line + self.process.stderr.read()
        self.port = int(found[1])
        self.process.stderr.readline()

    def send(self, method: str, path: str, body: Any = None, role: str | None = "admin", **headers: str) -> tuple[int, Any]:
        """role None: no token."""
        sent = {name.replace("_", "-"): value for name, value in headers.items()}
        if role:
            sent["Authorization"] = f"Bearer {TOKENS.get(role) or self.tokens.read_text().strip()}"
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)) as connection:
            connection.request(method, path, body if isinstance(body, bytes | None) else json.dumps(body).encode(), sent)
            reply = connection.getresponse()
            return reply.status, json.loads(reply.read())

    def hook(self, name: str, body: bytes, stamp: int, role: str | None = None, path: str = "/hooks/") -> tuple[int, Any]:
        mac = hmac.new(HOOK_SECRET.encode(), f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()
        return self.send("POST", path + name, body, role, X_Unop_Timestamp=str(stamp), X_Unop_Signature=f"sha256={mac}")

    def until(self, run_id: str, state: str) -> Any:
        end = time.monotonic() + 30
        while (run := self.send("GET", f"/api/runs/{run_id}")[1])["state"] != state:
            assert time.monotonic() < end, run
            time.sleep(0.05)
        return run

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            self.process.communicate(timeout=30)


@pytest.fixture
def box(tmp_path: Path) -> Iterator[Sandbox]:
    with closing(MockApi()) as api:
        box = Sandbox(tmp_path, api)
        box.allow()
        yield box


@pytest.fixture
def serve(box: Sandbox) -> Iterator[Callable[..., Server]]:
    made: list[Server] = []

    def start(module: str = "unop_daemon.server", token: str = "daemon") -> Server:
        made.append(Server(box, module, token))
        return made[-1]

    yield start
    for server in made:
        server.stop()


def operator(box: Sandbox, keys: str, tables: str = "") -> None:
    box.policy.write_text(f"{keys}\n{box.policy.read_text()}{tables}\n")


def accept(box: Sandbox, path: Path) -> None:
    """What a person does with 'unop check --accept' in a terminal."""
    own, box.workflow = box.workflow, path
    box.accept()
    box.workflow = own


def waiting(box: Sandbox) -> tuple[str, str]:
    """Start the workflow. Return the run ID and the ID of its open approval."""
    result = box.run()
    assert result.code == 75, result
    return result.json["run_id"], result.json["approvals"][0]["approval_id"]


def approvals(box: Sandbox, run_id: str) -> list[tuple[str, str | None]]:
    return [(row["state"], row["actor"]) for row in box.rows(
        "SELECT p.* FROM approvals p JOIN tool_calls USING (call_id) JOIN step_attempts a USING (attempt_id) WHERE a.run_id = ? ORDER BY p.rowid", run_id)]


# 1. unop-daemon + unop-access + ctx.approve + the webhook of a workflow file.

ACTIONS: list[tuple[str, str, Any, tuple[int, int, int, int]]] = [  # the codes for viewer, operator, approver, admin
    ("GET", "/api/runs", None, (200, 200, 200, 200)),
    ("GET", "/api/runs/{run}", None, (200, 200, 200, 200)),
    ("GET", "/api/approvals", None, (200, 200, 200, 200)),
    ("POST", "/api/runs/{run}/steer", {"message": "Be short."}, (403, 202, 403, 202)),
    ("POST", "/api/runs/{run}/resume", {}, (403, 202, 403, 202)),
    ("POST", "/api/approvals/{approval}", {"grant": True, "as": "carol"}, (403, 403, 403, 202)),  # only the admin, as a hub, can name a user
    ("POST", "/api/runs", {"path": "workflow.py"}, (403, 202, 403, 202)),
    ("POST", "/api/runs/{run}/rollback", {}, (403, 403, 403, 202)),
    ("POST", "/api/runs/{spare}/kill", {}, (403, 403, 403, 202)),
    ("POST", "/api/kill-all", {}, (403, 403, 403, 200)),
    ("POST", "/api/rearm", {}, (403, 403, 403, 200)),
]


def test_each_role_at_a_run_that_waits_for_ctx_approve(box: Sandbox, serve: Callable[..., Server]) -> None:
    box.write(ASK)
    box.policy.with_name("daemon.toml").write_text(USERS)
    daemon = serve()
    ends = {}
    for column, role in enumerate(ROLES):
        (run, approval), (spare, _) = waiting(box), waiting(box)
        codes = []
        for method, path, body, _ in ACTIONS:
            codes.append(daemon.send(method, path.format(run=run, approval=approval, spare=spare), body, role)[0])
            if "/approvals/" in path and codes[-1] == 202:
                daemon.until(run, "SUCCEEDED")
        assert codes == [row[3][column] for row in ACTIONS], role
        if role == "admin":
            daemon.until(run, "ROLLED_BACK")
        ends[role] = box.state(run), box.state(spare), approvals(box, run)
    assert ends == {"viewer": ("WAITING_APPROVAL", "WAITING_APPROVAL", [("PENDING", None)]), "operator": ("WAITING_APPROVAL", "WAITING_APPROVAL", [("PENDING", None)]),
                    "approver": ("WAITING_APPROVAL", "WAITING_APPROVAL", [("PENDING", None)]),
                    "admin": ("ROLLED_BACK", "FAILED", [("CONSUMED", f"admin/carol {UID}")])}  # "as" never hides the user who signed in


def test_a_signature_starts_a_run_and_only_an_approver_grants(box: Sandbox, serve: Callable[..., Server]) -> None:
    box.write(ASK, extra='# [tool.unop.webhook]\n# enabled = true\n# name = "deploy"\n# secret_ref = "env://HOOK_SECRET"\n')
    box.policy.with_name("daemon.toml").write_text(USERS)
    daemon, now, body = serve(), int(time.time()) + 2, b'{"tag": "v1"}'
    for role in ROLES:  # no role replaces the signature
        assert daemon.send("POST", "/hooks/deploy", body, role) == (401, {"error": "the signature is not valid"})
    assert daemon.hook("deploy", body, now + 900)[0] == 401 and daemon.send("GET", "/api/runs") == (200, [])
    status, started = daemon.hook("deploy", body, now)
    assert status == 202
    run = started["run_id"]
    [approval] = daemon.until(run, "WAITING_APPROVAL")["approvals"]
    address = f"/api/approvals/{approval['approval_id']}"
    assert daemon.hook("", b'{"grant": true}', now, path=address)[0] == 401  # the signature opens only /hooks
    assert daemon.hook("deploy", body, now, "admin") == (409, {"error": "this delivery was already received"})
    assert daemon.send("POST", address, {"grant": True}, "operator") == (403, {"error": "the user operator cannot do this"})
    assert daemon.send("POST", address, {"grant": True}, "approver")[0] == 202
    assert daemon.until(run, "SUCCEEDED")["output"] == {"event": {"tag": "v1"}, "granted": True}
    assert approvals(box, run) == [("CONSUMED", f"approver {UID}")]
    daemon.stop()
    daemon = serve()  # it remembers the deliveries, thus only the window of 5 minutes counts
    assert [daemon.hook("deploy", body, stamp)[0] for stamp in (now, now - 320)] == [409, 401]
    assert daemon.hook("deploy", body, now - 240)[0] == 202 and len(daemon.send("GET", "/api/runs")[1]) == 2


# 2. ctx.approve + unop-gates + unop-codeword + a verifier workflow.

VERIFIER = '''# /// script
# [tool.unop]
# name = "verify"
# ///
import asyncio
from unop import Workflow
from unop_gates import ApprovalVerdict
wf = Workflow()
@wf.step("judge")
async def judge(ctx) -> ApprovalVerdict:
    request = ctx.vars["action"]["request"]
    BODY
'''
KNOWS = 'return ApprovalVerdict(approved=(request["op"], request["args"]["reason"]) == ("APPROVE", "Deploy?"), reason="known")'
JUDGE = '{ workflow = { path = "~/gate/verify.py" } }'


def gate(box: Sandbox, table: str, verdict: str = KNOWS) -> str:
    """Set the gate of the operator, accept the verifier, and return a new codeword."""
    path = box.home / "gate/verify.py"
    path.parent.mkdir()
    path.write_text(VERIFIER.replace("BODY", verdict))
    accept(box, path)
    operator(box, 'approval = "compose"', f"[plugins.compose]\n{table}\n")
    return box._run([sys.executable, "-m", "unop_codeword", "new"], check=True).out.strip()


def resume(box: Sandbox, run_id: str, word: str) -> Any:
    box.env["UNOP_CODEWORD"] = word
    try:
        return box.cli("resume", run_id, "--json")
    finally:
        del box.env["UNOP_CODEWORD"]


@pytest.mark.parametrize(("table", "verdict", "receipt"), [
    (f'all = [{JUDGE}, "codeword"]', KNOWS, "all: JUDGE, codeword (WHO)"),
    (f'quorum = {{ required = 2, drivers = ["terminal", {JUDGE}, "codeword"] }}', KNOWS, "quorum 2/3: JUDGE, codeword (WHO)"),
    (f'escalate = {{ primary = {JUDGE}, timeout_s = 3, fallback = "codeword" }}', "await asyncio.sleep(60)", "escalate: fallback codeword (WHO)")], ids=["all", "quorum", "escalate"])
def test_the_receipt_of_a_composed_gate_is_in_the_row_and_in_the_chain(box: Sandbox, table: str, verdict: str, receipt: str) -> None:
    word = gate(box, table, verdict)
    box.write(ASK)
    run, _ = waiting(box)
    assert approvals(box, run) == [("PENDING", None)] and not box.rows("SELECT 1 FROM events WHERE type IN ('approval.GRANTED', 'approval.DENIED')")
    done = resume(box, run, word)
    assert done.code == 0 and done.json["output"]["granted"] is True, done
    [row] = box.rows("SELECT * FROM approvals")
    [event] = box.rows("SELECT * FROM events WHERE type IN ('approval.GRANTED', 'approval.DENIED')")
    assert (row["state"], event["type"]) == ("CONSUMED", "approval.GRANTED")
    payload = json.loads(event["payload"])
    assert (payload["approval"], payload["actor"], payload["action_digest"]) == (row["approval_id"], row["actor"], row["action_digest"])
    judge = re.search(r'workflow verify\.py \((\S+) "known"\)', row["actor"])
    assert row["actor"] == f"compose ({receipt.replace('JUDGE', judge[0] if judge else '').replace('WHO', system.user())})"
    if judge:  # the receipt leads to the run of the verifier, and that run saw this action
        with closing(sqlite3.connect(box.home / "gate/.runtime/journal.db")) as journal:
            [(state, given)] = journal.execute("SELECT state, input FROM runs WHERE run_id = ?", (judge[1],))
        action = json.loads(given)["vars"]["action"]
        assert (state, action["digest"], action["run_id"]) == ("SUCCEEDED", row["action_digest"], run)
    assert box.cli("verify-log", run).code == 0 and word.encode() not in box.db.read_bytes()
    second, _ = waiting(box)
    assert resume(box, second, word).code == 75  # one word is for one question


def test_a_denial_of_the_verifier_is_final_and_spends_no_word(box: Sandbox) -> None:
    word = gate(box, f'all = [{JUDGE}, "codeword"]', 'return ApprovalVerdict(approved=False, reason="no")')
    box.write(ASK)
    box.env["UNOP_CODEWORD"] = word
    done = box.run()
    assert done.code == 0 and done.json["output"]["granted"] is False, done
    [(state, actor)] = approvals(box, done.json["run_id"])
    assert state == "DENIED" and re.fullmatch(r'compose \(all denied: workflow verify\.py \(\S+ "no"\)\)', str(actor))
    [item] = json.loads(box.policy.with_name("codewords.json").read_text())["words"]
    assert item["used_for"] is None and box.cli("verify-log").code == 0


def test_the_daemon_cannot_grant_a_question_with_an_added_driver(box: Sandbox, serve: Callable[..., Server]) -> None:
    word = gate(box, f"all = [{JUDGE}]")
    box.write(ASK.replace('"Deploy?"', '"Deploy?", driver="codeword"'))
    box.policy.with_name("daemon.toml").write_text(USERS)
    daemon = serve()
    (run, approval), (other, refused) = waiting(box), waiting(box)
    for role in ("approver", "admin"):
        status, answer = daemon.send("POST", f"/api/approvals/{approval}", {"grant": True}, role)
        assert status == 409 and "must decide" in answer["error"]
    assert daemon.send("POST", f"/api/runs/{run}/resume", {}, "operator")[0] == 202  # it only asks the drivers again
    daemon.until(run, "WAITING_APPROVAL")
    assert approvals(box, run) == [("PENDING", None)]
    assert daemon.send("POST", f"/api/approvals/{refused}", {"grant": False}, "approver")[0] == 202
    assert daemon.until(other, "SUCCEEDED")["output"]["granted"] is False and approvals(box, other) == [("DENIED", f"approver {UID}")]
    assert resume(box, run, word).json["output"]["granted"] is True
    [(state, actor)] = approvals(box, run)
    assert state == "CONSUMED" and re.fullmatch(r'compose \(all: workflow verify\.py \(\S+ "known"\)\)\+codeword', str(actor))


# 3. Parallel routes + metrics + archive and prune + unop-graphql.

PARALLEL = '''
import asyncio
from unop.contracts import AgentDone, RunnerCapabilities, RunnerSpec

class Runner:
    """Answer with the output, model, and tokens that the prompt has."""
    def spec(self, model):
        return RunnerSpec("fake", "1", "asked", {}, RunnerCapabilities("strict", True, "native"))
    async def start(self, req, invoke):
        output, model, asked, answered = req.prompt.split("/")
        return AgentDone(output, model, {"input_tokens": int(asked), "output_tokens": int(answered)})

wf.runner = Runner()

@wf.step("sort")
async def sort(ctx): return await ctx.agent.run("sorted/small/100/10")
@wf.step("left")
async def left(ctx): return await ctx.agent.run("L/large/20/2")
@wf.step("right")
async def right(ctx): return await ctx.approve("Publish?")
@wf.step("check")
async def check(ctx): return "checked"
@wf.step("quick")
async def quick(ctx): return await ctx.agent.run("Q/small/3/1")
@wf.step("slow")
async def slow(ctx): await asyncio.sleep(60)
@wf.step("last")
async def last(ctx): return "done"
'''
ROUTES = '''[[routes]]
from = "sort"
to = ["left", "right"]
join = "all"
join_to = "check"

[[routes]]
from = "check"
to = ["quick", "slow"]
join = "any"
join_to = "last"
'''
METRICS = "startedAt endedAt durationMs inputTokens outputTokens reportedModel"
RUN = f"""query ($id: ID!, $cold: Boolean) {{ run(id: $id, includeArchived: $cold) {{ runId state output {METRICS}
  attempts {{ step state output {METRICS} }} approvals {{ state actor step }} events {{ seq type payload at }} }} }}"""


def test_graphql_gives_the_same_run_from_the_journal_and_from_an_archive(box: Sandbox, serve: Callable[..., Server]) -> None:
    operator(box, "", '[retention]\nhot_days = 0\nmax_hot_bytes = 1\ncompression = "xz"\narchive_dir = "cold"\n')
    (box.work / "routes.toml").write_text(ROUTES)
    box.write(PARALLEL)
    server = serve("unop_graphql.server", "graphql")

    def ask(query: str, **variables: Any) -> Any:
        status, answer = server.send("POST", "/graphql", {"query": query, "variables": variables})
        assert status == 200 and "errors" not in answer, answer
        return answer["data"]

    def run(*decision: str) -> str:
        run_id, approval = waiting(box)
        assert box.cli("approve", approval, *decision).code == 0
        done = box.cli("resume", run_id, "--json")
        assert done.code == 0 and done.json["output"] == "done", done
        return run_id

    old = run()
    hot = ask(RUN, id=old, cold=False)["run"]
    assert (hot["state"], hot["inputTokens"], hot["outputTokens"], hot["reportedModel"]) == ("SUCCEEDED", 123, 13, "small, large")
    assert hot["durationMs"] == round((hot["endedAt"] - hot["startedAt"]) * 1000)
    assert {row["step"]: (row["state"], row["output"], row["inputTokens"], row["outputTokens"], row["reportedModel"]) for row in hot["attempts"]} == {
        "sort": ("SUCCEEDED", "sorted", 100, 10, "small"), "left": ("SUCCEEDED", "L", 20, 2, "large"), "right": ("SUCCEEDED", True, None, None, None),
        "check": ("SUCCEEDED", "checked", None, None, None), "quick": ("SUCCEEDED", "Q", 3, 1, "small"),
        "slow": ("FAILED_CLEAN", None, None, None, None), "last": ("SUCCEEDED", "done", None, None, None)}
    assert hot["approvals"] == [{"state": "CONSUMED", "actor": hot["approvals"][0]["actor"], "step": "right"}] and hot["approvals"][0]["actor"]

    assert box.cli("journal", "archive").out.startswith("1 runs in ") and box.cli("journal", "prune").out == "1 runs deleted\n"
    [file] = (box.work / "cold").iterdir()
    assert file.name.endswith(".ndjson.xz") and ask(RUN, id=old, cold=False)["run"] is None
    assert ask(RUN, id=old, cold=True)["run"] == hot  # receipts, metrics, and events too

    new = run("--deny")
    found = ask("query ($cold: Boolean) { runs(includeArchived: $cold) { runId inputTokens approvals { state } } }", cold=True)["runs"]
    assert found == [{"runId": new, "inputTokens": 123, "approvals": [{"state": "DENIED"}]}, {"runId": old, "inputTokens": 123, "approvals": [{"state": "CONSUMED"}]}]
    assert [row["runId"] for row in ask("{ runs { runId } }")["runs"]] == [new]
    status, answer = server.send("POST", "/graphql", {"query": 'mutation { run(id: "x") { runId } }'})
    assert status == 400 and "read-only" in answer["errors"][0]["message"]
    assert box.cli("verify-log").out.count("OK ") == 2


# 4. unop-sign + unop verify-log.

STEPS = '''
@wf.step("one")
async def one(ctx): return (await create(ctx, "a")).body["id"]
@wf.step("two")
async def two(ctx): return await ctx.approve("Go on?")
@wf.step("three")
async def three(ctx): return (await create(ctx, "b")).body["id"]
'''


@pytest.fixture
def signed(box: Sandbox) -> Sandbox:
    """Each run writes a signed receipt at its end."""
    key = box.policy.with_name("key")
    assert box.cli("sign", "--new-key", str(key)).code == 0
    operator(box, 'events = ["sign"]', f'[plugins.sign]\nkey = "{key}"\npublic_key = "{key}.pub"\n')
    box.write(STEPS)
    return box


def verify(box: Sandbox, run_id: str, *flags: str) -> Any:
    return box.cli("sign", "--verify", str(box.work / f".runtime/receipts/{run_id}.json"), *flags)


def test_a_receipt_covers_steps_approvals_and_a_rollback_and_survives_a_prune(signed: Sandbox) -> None:
    run = signed.succeed()
    assert verify(signed, run, "--journal").json["state"] == "SUCCEEDED"
    assert signed.cli("rollback", run).code == 0 and signed.api.deleted == ["b", "a"]
    facts = verify(signed, run, "--journal").json
    assert (facts["valid"], facts["state"], facts["calls"], facts["journal"]) == (True, "ROLLED_BACK", 5, "same")
    assert [row["decision"] for row in facts["approvals"]] == ["GRANTED"] * 3 and {row["actor"] for row in facts["approvals"]} == {actor for _, actor in approvals(signed, run)}
    assert signed.cli("verify-log", run).out == f"OK   {run}  {facts['events']} events\n"

    assert signed.cli("journal", "archive", "--before", "0s").code == signed.cli("journal", "prune", "--before", "0s").code == 0
    log = signed.cli("verify-log", run)
    assert log.code == 0 and log.out.startswith(f"OK   {run}  {facts['events']} events in ")
    assert verify(signed, run).json == {name: value for name, value in facts.items() if name != "journal"}
    gone = verify(signed, run, "--journal")
    assert gone.code == 1 and "was deleted by 'unop journal prune'. Its archive: " in gone.err


@pytest.mark.parametrize(("change", "words"), [
    ("UPDATE tool_calls SET request = replace(request, '\"a\"', '\"z\"') WHERE request LIKE '%\"a\"%'", "the request of call"),
    ("UPDATE tool_calls SET state = 'APPLIED' WHERE state = 'UNDONE'", "the state of call"),
    ("UPDATE approvals SET actor = 'eve'", "was changed"),
    ("UPDATE approvals SET state = 'DENIED'", "was changed"),
    ("DROP TRIGGER events_no_delete; DELETE FROM events WHERE type = 'call.UNDONE'", "an event before it is missing")])
def test_verify_log_and_the_receipt_find_the_same_change(signed: Sandbox, change: str, words: str) -> None:
    run = signed.succeed()
    assert signed.cli("rollback", run).code == 0
    assert signed.cli("verify-log").code == verify(signed, run, "--journal").code == 0
    with closing(sqlite3.connect(signed.db)) as journal:
        journal.executescript(change)
    log, receipt = signed.cli("verify-log"), verify(signed, run, "--journal")
    assert log.code == 1 and log.out.startswith(f"BAD  {run}") and words in log.out
    assert receipt.code == 1 and words in receipt.err
    assert verify(signed, run).code == 0  # the receipt itself did not change


def test_a_grant_that_nobody_gave_gets_no_receipt(signed: Sandbox) -> None:
    run, _ = waiting(signed)
    signed.tamper("UPDATE approvals SET state = 'GRANTED'")
    signed.finish(run)
    log = signed.cli("verify-log", run)
    assert log.code == 1 and "approval" in log.out
    assert not (signed.work / f".runtime/receipts/{run}.json").exists() and signed.cli("sign", run).code == 1


# 5. unop-studio + unop-access + unop check.

RACE = '''
@wf.step("sort")
async def sort(ctx): return 1
@wf.step("left", retries=1)  # one more time
async def left(ctx): return "L"
@wf.step("right")
async def right(ctx): raise RuntimeError("this branch fails")
@wf.step("last")
async def last(ctx): return "done"
'''
COMMENTED = '''# Who works on a ticket
[[routes]]
from = "sort"
to = ["left", "right"]  # at the same time
join = "all"  # both must succeed
join_to = "last"
'''


def test_an_edit_in_the_studio_changes_the_next_accepted_run(box: Sandbox, serve: Callable[..., Server]) -> None:
    routes = box.work / "routes.toml"
    routes.write_text(COMMENTED)
    box.policy.write_text("")  # no rule covers the workflow: each version needs an acceptance
    box.policy.with_name("daemon.toml").write_text(USERS)
    box.write(RACE)
    assert box.run().json["state"] == "FAILED"
    studio = serve("unop_studio")
    status, graph = studio.send("GET", "/api/panels/studio/graph?path=workflow.py", role="viewer")
    [route] = [node for node in graph["nodes"] if node["kind"] == "route"]
    assert status == 200 and route["rows"] == [{"to": ["left", "right"], "join": "all", "join_to": "last", "text": "always"}] and graph["problems"] == []

    def edit(role: str = "admin", **change: Any) -> tuple[int, Any]:
        return studio.send("POST", "/api/panels/studio/edit", {"path": "workflow.py", "versions": graph["versions"], "change": change}, role)

    table = graph["routes"][0]["table"]
    first: dict[str, Any] = {"kind": "routes", "source": "routes.toml", "index": 0, "value": table | {"join": "any"}}
    before = routes.read_text(), box.workflow.read_text()
    assert [edit(role, **first)[0] for role in TOKENS] == [403, 403, 403]
    for wrong, words in (({"to": ["left", "sort"]}, "must be a later step"), ({"join": "some"}, "RouteTable.join: Input should be 'all' or 'any'"), ({"join": "any", "to": ["left", "end"]}, "a branch to end has no step")):
        status, answer = edit(**first | {"value": table | wrong})
        assert status == 409 and "unop check refuses this change" in answer["error"] and words in answer["error"]
    assert (routes.read_text(), box.workflow.read_text()) == before

    status, answer = edit(**first)
    assert status == 200 and routes.read_text() == COMMENTED.replace('join = "all"', 'join = "any"')
    graph = answer["graph"]
    assert edit(kind="step", name="left", value={"retries": 2})[0] == 200
    assert box.workflow.read_text() == before[1].replace("retries=1)", "retries=2)") and 'join = "any"' in routes.read_text()
    checked = box.cli("check", str(box.workflow), "--json")
    assert checked.code == 0 and checked.json["problems"] == []
    assert box.run().code == 77  # the studio cannot accept its own change
    box.accept()
    assert box.run().json["output"] == "done"


# 6. docs/multi-human-approvals.md: unop-gates + unop-daemon + unop-access. The commands and the outputs come from the page.

@pytest.mark.skipif(os.name == "nt" or not all(map(shutil.which, ("bash", "curl", "openssl"))), reason="the recipe needs bash, curl, and openssl")
def test_the_recipe_for_two_of_three_persons(tmp_path: Path) -> None:
    text = (Path(__file__).parents[2] / "docs/multi-human-approvals.md").read_text(encoding="utf-8")
    parts = re.findall(r"^```bash\n(.*?)^```$(?:\n\n^```text\n(.*?)^```$)?", text, re.M | re.S)
    server = next(index for index, (code, _) in enumerate(parts) if code.startswith("unop-daemon "))
    with closing(socket.socket()) as probe:
        probe.bind(("127.0.0.1", 0))
        port = str(probe.getsockname()[1])
    bin_ = Path(sys.executable).parent
    env = {"HOME": str(tmp_path), "PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}", "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)}

    def bash(code: str) -> str:
        done = subprocess.run(["bash", "-e", "-c", code], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, code + done.stdout + done.stderr
        return done.stdout

    assert parts[server - 1][0].endswith(" --accept\n")
    bash("\n".join(code for code, _ in parts[:server - 1]))
    import pty  # not on Windows

    person, terminal = pty.openpty()  # the operator reads the plan in a terminal, and answers
    os.write(person, b"y\n")
    accepted = subprocess.run(["bash", "-c", parts[server - 1][0]], env=env, cwd=tmp_path, stdin=terminal, capture_output=True, text=True, timeout=60)
    os.close(person), os.close(terminal)
    assert accepted.returncode == 0 and "3: terminal; terminal; terminal" in accepted.stdout + accepted.stderr, accepted
    assert {path.name: path.stat().st_mode & 0o777 for path in (tmp_path / ".config/unop").glob("*.token")} == dict.fromkeys(("requester.token", "alice.token", "bob.token", "carol.token"), 0o600)
    with subprocess.Popen(["bash", "-c", f"exec {parts[server][0].strip()} --port {port}"], env=env, cwd=tmp_path, text=True, stderr=subprocess.PIPE) as daemon:
        try:
            assert daemon.stderr and f":{port}/" in (line := daemon.stderr.readline()), line + daemon.stderr.read()
            # A person is slower than this test: wait for the question before first(), and for the end of the run before its result.
            ready = 'for _ in $(seq 200); do api alice {} | grep -q {} && break; sleep 0.1; done\n'
            code = "".join(ready.format("approvals", "approval_id") * ("$(first)" in block) + ready.format("'runs?limit=1'", "SUCCEEDED") * block.startswith("run=") + block + "echo ===\n"
                           for block, _ in parts[server + 1:])
            output = bash(code.replace("7070", port) + ready.format("'runs?limit=1'", "SUCCEEDED").replace("7070", port) + "unop runs\n")
        finally:
            daemon.terminate()
    *shown, runs = output.split("===\n")
    assert len(shown) == len(parts) - server - 1 and all(wanted for _, wanted in parts[server + 1:])
    for (block, wanted), found in zip(parts[server + 1:], shown, strict=True):
        assert re.fullmatch(re.escape(re.sub(r"\n+", "\n", wanted)).replace(r"\.\.\.", ".*"), re.sub(r"\n+", "\n", found)), f"{block}\n{found}\n{wanted}"
    with closing(sqlite3.connect(tmp_path / "two-persons/.runtime/journal.db")) as journal:
        assert [json.loads(row[0]) for row in journal.execute("SELECT output FROM runs ORDER BY rowid")] == ["released", "not released"], runs
        assert [row[0] for row in journal.execute("SELECT state FROM approvals ORDER BY rowid")] == ["CONSUMED", "DENIED"]


@pytest.mark.parametrize("module", ["unop_a2a", "unop_daemon", "unop_graphql", "unop_hub"])
def test_a_server_starts_without_a_lookup_of_its_name(module: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """HTTPServer calls getfqdn at the start. On a computer without reverse DNS, a server then needed 35 s."""
    monkeypatch.setattr(socket, "getfqdn", lambda name="": pytest.fail("a name lookup"))
    server = importlib.import_module(f"{module}.server").Server
    bare = server.__new__(server)
    socketserver.TCPServer.__init__(bare, ("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
    bare.server_close()
