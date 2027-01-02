"""Offline tests: a real journal from real runs, and the real program."""

import http.client
import json
import signal
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from unop_graphql import engine

FLOW = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "NAME"
# tools = ["note"]
# ///
from unop import Workflow
from unop.contracts import ToolCall
wf = Workflow()

@wf.undo("remove")
async def remove(ctx, data): pass

@wf.tool(undo="remove")
async def note(ctx, text: str) -> str:
    return text

@wf.step("work")
async def work(ctx):
    BODY
'''
VALUE = "the-secret-value-0123456789"


@pytest.fixture(scope="module")
def box(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A workspace with two successful runs and one failed run."""
    root = tmp_path_factory.mktemp("box")
    (root / "home/.config/unop").mkdir(parents=True)
    (root / "home/.config/unop/policy.toml").write_text('tools = ["note"]\n')
    for name, body, times in (("good", 'return {"team": ctx.vars["team"]}', 2), ("bad", 'raise ValueError("disk full")', 1)):
        (root / name).mkdir()
        (root / name / "workflow.py").write_text(FLOW.replace("NAME", name).replace("BODY", body))
        for _ in range(times):
            subprocess.run([sys.executable, "-m", "unop.cli", "run", f"{name}/workflow.py", "--var", "team=ops"], cwd=root,
                           env=environment(root), capture_output=True, timeout=60)
    return root


def environment(root: Path) -> dict[str, str]:
    return {"HOME": str(root / "home"), "PATH": "/usr/bin:/bin", "PYTHONPATH": ":".join(path for path in sys.path if path)}


def data(root: Path, query: str, **variables: Any) -> Any:
    answer = engine.run(root, query, variables)
    assert "errors" not in answer, answer
    return answer["data"]


def refused(root: Path, query: str, words: str) -> None:
    answer = engine.run(root, query)
    assert not answer.get("data") and words in answer["errors"][0]["message"], answer


def test_typed_queries(box: Path) -> None:
    found = data(box, "{ summary { runs byState { key count } byWorkflow { key count } } }")["summary"]
    assert found == {"runs": 3, "byState": [{"key": "SUCCEEDED", "count": 2}, {"key": "FAILED", "count": 1}],
                     "byWorkflow": [{"key": "good", "count": 2}, {"key": "bad", "count": 1}]}
    runs = data(box, "query($s: String) { runs(state: $s) { runId workflow output input attempts { step state calls { callId } } } }",
                s="SUCCEEDED")["runs"]
    assert [run["output"] for run in runs] == [{"team": "ops"}] * 2 and runs[0]["attempts"] == [
        {"step": "work", "state": "SUCCEEDED", "calls": []}]
    run = data(box, "query($id: ID!) { run(id: $id) { state events { type seq payload } } }", id=runs[0]["runId"])["run"]
    assert run["events"][-1]["type"] == "run.SUCCEEDED" and [e["seq"] for e in run["events"]] == sorted(e["seq"] for e in run["events"])
    assert data(box, '{ run(id: "absent") { state } }') == {"run": None}
    [failed] = data(box, '{ attempts(state: "FAILED_CLEAN") { runId error } }')["attempts"]
    assert "disk full" in failed["error"]
    assert "disk full" in data(box, '{ runs(state: "FAILED") { error } }')["runs"][0]["error"]
    assert data(box, '{ runs(state: "SUCCEEDED", limit: 1) { error } }') == {"runs": [{"error": None}]}
    newest = data(box, "{ runs(limit: 1) { runId createdAt } }")["runs"][0]
    older = data(box, "query($t: Float) { runs(before: $t) { runId } }", t=newest["createdAt"])["runs"]
    assert len(older) == 2 and newest["runId"] not in str(older)


def test_calls_approvals_and_their_run(box: Path, tmp_path: Path) -> None:
    """These rows come from a copy of the journal, because a call needs a model or a server."""
    copy(box, tmp_path)
    with sqlite3.connect(tmp_path / ".runtime/journal.db") as journal:
        [attempt] = journal.execute("SELECT attempt_id FROM step_attempts LIMIT 1").fetchone()
        journal.execute("INSERT INTO tool_calls (call_id, attempt_id, ordinal, generation, state, risk, request, request_digest, external_key, response, undo_handler, undo_data, irreversible, applied_seq) VALUES ('c1', ?, 1, 1, 'APPLIED', 'mutate', ?, 'd', 'k', '{\"status\": 201}', 'remove', 'private', 0, 1)",
                        (attempt, json.dumps({"op": "POST", "target": "https://x/y", "secret_ref": "env://GRAPHQL_TEST"})))
        journal.execute("INSERT INTO approvals VALUES ('ap-1', 'c1', 'd', 'GRANTED', 'uid:1', 4102444800)")
    journal.close()
    [call] = data(tmp_path, '{ calls(risk: "mutate") { state step runId request response undo irreversible approvals { approvalId actor } } }')["calls"]
    assert call["request"]["op"] == "POST" and call["response"] == {"status": 201} and call["irreversible"] is False
    assert call["approvals"] == [{"approvalId": "ap-1", "actor": "uid:1"}]
    query = "query($r: ID) { approvals(runId: $r, state: \"GRANTED\") { step expiresAt } calls(runId: $r) { callId } }"
    assert data(tmp_path, query, r=call["runId"])["approvals"] == [{"step": "work", "expiresAt": 4102444800}]
    assert "undoData" not in engine.SCHEMA  # it can contain data that only the undo handler needs


def copy(box: Path, target: Path) -> None:
    (target / ".runtime").mkdir()
    source = sqlite3.connect(box / ".runtime/journal.db")
    with sqlite3.connect(target / ".runtime/journal.db") as journal:
        source.backup(journal)
    journal.close()
    source.close()


def test_the_journal_opens_read_only(box: Path) -> None:
    connection = engine.connect(box)
    for statement in ("DELETE FROM runs", "UPDATE runs SET state = 'x'", "INSERT INTO events (seq, run_id, type, payload, at) VALUES (99999, 'r', 't', '{}', 0)", "CREATE TABLE x (y)"):
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute(statement)
    connection.close()


def test_mutations_are_refused(box: Path) -> None:
    refused(box, 'mutation { kill(id: "x") { state } }', "a mutation is not permitted")
    refused(box, "subscription { runs { runId } }", "a subscription is not permitted")
    refused(box, "query a { summary { runs } } mutation b { x }", "a mutation is not permitted")
    refused(box, "type Mutation { x: Int }", "only queries")


@pytest.mark.parametrize("query, words", [
    ("{ __schema { types { " + "fields { type { " * 6 + "name" + " } }" * 6 + " } } }", "levels"),
    ("{ ...a } " + "".join(f"fragment {x} on Query {{ __schema {{ types {{ fields {{ type {{ ofType {{ ofType {{ ofType {{ name }} }} }} }} }} }} }} ...{y} }} "
                           for x, y in (("a", "b"),)) + "fragment b on Query { __schema { types { fields { type { fields { type { fields { type { fields { name } } } } } } } } } }", "depth"),
    ("{ ...a } fragment a on Query { ...b } fragment b on Query { ...a }", "uses itself"),
    ("{ " + "a { " * 900, "nested too deeply"),
    ("{ ...f0 } " + "".join(f"fragment f{n} on Query {{ x{n}: summary {{ runs }} ...f{n + 1} ...f{n + 1} }} " for n in range(12))
     + "fragment f12 on Query { summary { runs } }", "fields"),
    ("{ " + " ".join(f"a{n}: summary {{ runs }}" for n in range(300)) + " }", "fields"),
    ("{ " + "a " * 3000 + "}", "token"),
    ("#" * 30_000, "longer"),
    ("{ runs(limit: 0) { runId } }", "limit must be"),
    ("{ runs(limit: 201) { runId } }", "limit must be"),
    ("{ runs(limit: null) { runId } }", "limit must be"),
    ("{ runs { password } }", "Cannot query field"),
    ("{ runs(state: \"' OR 1=1 --\") { runId } } }", "Syntax Error"),
])
def test_large_and_wrong_queries_are_refused(box: Path, query: str, words: str) -> None:
    refused(box, query, words)


def test_a_filter_is_a_value_and_not_sql(box: Path) -> None:
    assert data(box, "{ runs(state: \"' OR 1=1 --\") { runId } }") == {"runs": []}


def test_row_and_time_limits(box: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine, "MAX_ROWS", 4)
    refused(box, "{ runs { attempts { step } } }", "more than 4 rows")
    monkeypatch.setattr(engine, "MAX_S", -1.0)
    monkeypatch.setattr(engine, "MAX_ROWS", 5000)
    refused(box, "{ runs { runId } }", "seconds")


def test_no_journal(tmp_path: Path) -> None:
    refused(tmp_path, "{ summary { runs } }", "no journal")
    assert not (tmp_path / ".runtime").exists()


def test_values_are_redacted(box: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    copy(box, tmp_path)
    monkeypatch.setenv("GRAPHQL_TEST", VALUE)
    with sqlite3.connect(tmp_path / ".runtime/journal.db") as journal:
        [attempt] = journal.execute("SELECT attempt_id FROM step_attempts LIMIT 1").fetchone()
        journal.execute("INSERT INTO tool_calls (call_id, attempt_id, ordinal, generation, state, risk, request, request_digest, external_key, response, undo_handler, undo_data, irreversible, applied_seq) VALUES ('c1', ?, 1, 1, 'APPLIED', 'read', '{\"secret_ref\": \"env://GRAPHQL_TEST\"}', 'd', 'k', NULL, NULL, NULL, 0, 1)",
                        (attempt,))
        journal.execute("UPDATE runs SET output = ?, workflow_id = ?", (json.dumps({"deep": [f"x {VALUE} y"]}), f"flow-{VALUE}"))
        journal.execute("UPDATE step_attempts SET error = ?", (f"failed with {VALUE}",))
    journal.close()
    answer = json.dumps(engine.run(tmp_path, "{ runs { workflow output attempts { error } } summary { byWorkflow { key } } }"))
    assert "[REDACTED]" in answer and VALUE not in answer
    assert VALUE not in json.dumps(engine.run(tmp_path, f'{{ x(y: "{VALUE}") }}', hidden=[VALUE]))


@pytest.fixture
def server(box: Path) -> Iterator[tuple[int, str]]:
    process = subprocess.Popen([sys.executable, "-m", "unop_graphql", "--root", str(box), "--port", "0"], env=environment(box),
                               stderr=subprocess.PIPE, text=True)
    assert process.stderr is not None
    port = int(process.stderr.readline().split(":")[-1].split("/")[0])
    process.stderr.readline()
    path = box / "home/.config/unop/graphql.token"
    assert path.stat().st_mode & 0o077 == 0
    yield port, path.read_text().strip()
    process.send_signal(signal.SIGTERM)
    assert process.wait(10) == 0


def send(port: int, method: str = "POST", path: str = "/graphql", body: bytes = b'{"query": "{ summary { runs } }"}', **headers: str) -> tuple[int, Any]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    connection.request(method, path, body, headers)
    reply = connection.getresponse()
    value = json.loads(reply.read())
    connection.close()
    return reply.status, value


def test_http(server: tuple[int, str]) -> None:
    port, token = server
    good = {"Authorization": f"Bearer {token}"}
    assert send(port, **good) == (200, {"data": {"summary": {"runs": 3}}})
    assert send(port, **good, Origin=f"http://127.0.0.1:{port}")[0] == 200
    for status, headers in ((401, {}), (401, {"Authorization": "Bearer wrong"}), (401, {"Authorization": "Bearer é"}), (401, {"Cookie": f"token={token}"}),
                            (421, good | {"Host": "evil.example"}), (403, good | {"Origin": "http://evil.example"}), (403, good | {"Origin": "null"})):
        assert send(port, **headers)[0] == status, headers
    assert send(port, "GET", **good)[0] == 405 and send(port, path="/x", **good)[0] == 404
    for body in (b"", b"[]", b"{", b'{"query": 1}', b'{"query": "{x}", "variables": []}', b"[" * 50_000):
        assert send(port, body=body, **good)[0] == 400, body[:20]
    assert send(port, body=b"x" * 100_001, **good)[0] == 413
    status, answer = send(port, body=json.dumps({"query": 'mutation { x(token: "%s") }' % token}).encode(), **good)
    assert status == 400 and "not permitted" in str(answer)
    assert token not in str(send(port, body=json.dumps({"query": "{ %s }" % token.replace("-", "_")}).encode(), **good))


def test_command_line(box: Path) -> None:
    def ask(*arguments: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-m", "unop_graphql", "--root", str(box), *arguments], env=environment(box),
                              capture_output=True, text=True, input=stdin, timeout=30)
    done = ask("--query", "query($w: String) { runs(workflow: $w) { state } }", "--variables", '{"w": "bad"}')
    assert done.returncode == 0 and json.loads(done.stdout) == {"data": {"runs": [{"state": "FAILED"}]}}
    assert json.loads(ask("--query", "-", stdin="{ summary { runs } }").stdout)["data"]["summary"]["runs"] == 3
    assert ask("--query", "mutation { x }").returncode == 1
    assert ask("--query", "{ x }", "--variables", "[]").returncode == 2
    assert "type Query" in ask("--schema").stdout


def test_address_and_names_of_a_proxy(box: Path) -> None:
    from unop_graphql.server import Server
    server = Server(0, box, "t" * 32, "0.0.0.0", ["data.example.com"])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    good = {"Authorization": "Bearer " + "t" * 32}
    try:
        assert server.server_address[0] == "0.0.0.0" and send(server.port, **good)[0] == 200
        assert send(server.port, **good, Host="data.example.com", Origin="https://data.example.com")[0] == 200
        assert send(server.port, **good, Host="other.example.com")[0] == 421
    finally:
        server.shutdown()
        server.server_close()
