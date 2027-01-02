"""Terminal style, the Next hints, and runs without effects. Each command runs in a new process with a private home."""

import http.server
import json
import os
import re
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from unop import term
from unop.dryrun import example

TOKEN = "token-0123456789-0123456789"
HEAD = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "demo"
# tools = ["note", "peek", "absent__tool"]
# {extra}
# [tool.unop.connections.api]
# base_url = "{url}"
# methods = ["GET", "POST", "DELETE"]
# paths = ["/v1/*"]
# secret_ref = "env://ABSENT_TOKEN"
# ///
import os, socket, subprocess
from pathlib import Path
from typing import Literal
from pydantic import BaseModel
from unop import Workflow
from unop.contracts import RunnerCapabilities, RunnerSpec

class Verdict(BaseModel):
    risk: Literal["high", "low"]
    score: int

class Live:
    def spec(self, model): return RunnerSpec("live", "1", "m", {{}}, RunnerCapabilities("strict", True, "native"))
    async def start(self, req, invoke): raise SystemExit("a live model was called")

wf = Workflow(runner=Live())

@wf.undo("remove")
async def take_back(ctx, data): await ctx.request("api", "DELETE", f"/v1/items/{{data['id']}}", irreversible=True)

@wf.tool(irreversible=True)
async def note(ctx, text: str) -> str:
    Path("EFFECT").touch()

@wf.tool(risk="read")
async def peek(ctx) -> str:
    Path("EFFECT").touch()

{body}
'''
FLOW = '''
@wf.step("read")
async def read(ctx) -> dict: return (await ctx.request("api", "GET", "/v1/items")).body

@wf.step("judge")
async def judge(ctx) -> Verdict: return await ctx.agent.run("judge", output_type=Verdict, tools=["note", "peek"])

@wf.step("make")
async def make(ctx):
    ctx.output_path("report.txt").write_text("x")
    return (await ctx.request("api", "POST", "/v1/items", undo="remove", json={})).body

@wf.main
async def main(ctx):
    found = await read(ctx)
    verdict = await judge(ctx)
    return await make(ctx) if verdict.risk == "low" else {"skipped": found}
'''


class Box:
    def __init__(self, tmp: Path) -> None:
        self.home, self.work = tmp / "home", tmp / "work"
        (self.home / ".config/unop").mkdir(parents=True)
        self.work.mkdir()
        self.seen: list[str] = []
        box = self

        class Server(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None: ...

            def do_GET(self) -> None:
                box.seen.append(f"{self.command} {self.path}")
                self.send_response(200)
                self.end_headers()

            do_POST = do_DELETE = do_GET

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Server)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.policy('tools = ["note", "peek", "absent__tool"]\n[connections.api]\nbase_url = "{url}"\nmethods = ["GET", "POST", "DELETE"]\npaths = ["/v1/*"]\nallow_private_network = true\nsecret_ref = "env://ABSENT_TOKEN"\n')

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def policy(self, text: str) -> None:
        (self.home / ".config/unop/policy.toml").write_text(text.replace("{url}", self.url))

    def write(self, body: str = FLOW, extra: str = "") -> None:
        (self.work / "flow.py").write_text(HEAD.format(url=self.url, body=body, extra=extra))

    def env(self, **env: str) -> dict[str, str]:
        return {"HOME": str(self.home), "PATH": os.environ["PATH"], "PYTHONPATH": ":".join(path for path in sys.path if path)} | env

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-m", "unop.cli", *args], cwd=self.work, env=self.env(**env), capture_output=True, text=True,
                              timeout=60, stdin=subprocess.DEVNULL)

    def files(self) -> set[str]:
        return {str(path.relative_to(self.work)) for path in self.work.rglob("*")}


@pytest.fixture
def box(tmp_path: Path) -> Iterator[Box]:
    box = Box(tmp_path)
    yield box
    box.server.shutdown()
    box.server.server_close()


SIMPLE = '''
@wf.step("one")
async def one(ctx): return {"x": 1}

@wf.step("two")
async def two(ctx):
    if Path("ask").exists(): await ctx.request("api", "POST", "/v1/items", irreversible=True)
    return 2
'''


def test_color_only_for_a_terminal(box: Box) -> None:
    box.write(SIMPLE)
    plain = box.run("run", "flow.py")
    assert plain.returncode == 0 and "\x1b" not in plain.stdout + plain.stderr and "✓" not in plain.stdout
    forced = box.run("run", "flow.py", CLICOLOR_FORCE="1")
    assert "\x1b[32m✓ SUCCEEDED" in forced.stdout
    for off in ({"NO_COLOR": "1", "CLICOLOR_FORCE": "1"}, {"CLICOLOR_FORCE": "0"}, {"TERM": "xterm"}):
        assert "\x1b" not in box.run("runs", **off).stdout, off


@pytest.mark.parametrize(("name", "value", "color"), [("TERM", "xterm", True), ("TERM", "dumb", False), ("NO_COLOR", "1", False), ("NO_COLOR", "", True)])
def test_a_real_terminal(box: Box, name: str, value: str, color: bool) -> None:
    box.write(SIMPLE)
    box.run("run", "flow.py")
    parent, child = pytest.importorskip("pty", exc_type=ImportError).openpty()
    process = subprocess.Popen([sys.executable, "-m", "unop.cli", "runs"], cwd=box.work, env=box.env(**{"TERM": "xterm", name: value}), stdout=child, stdin=child, stderr=child)
    process.wait(timeout=60)
    text = os.read(parent, 65536).decode()  # before the close: macOS then drops the text
    os.close(child)
    os.close(parent)
    assert ("\x1b[" in text) is color, text


def test_json_is_pure_also_with_forced_color(box: Box) -> None:
    box.write(SIMPLE)
    run = box.run("run", "flow.py", "--json", CLICOLOR_FORCE="1")
    run_id = json.loads(run.stdout)["run_id"]
    outputs = [box.run(*command, CLICOLOR_FORCE="1").stdout for command in (
        ("check", "flow.py", "--json"), ("runs", "--json"), ("replay", run_id, "--json"), ("run", "flow.py", "--dry-run", "--json"))]
    lines = box.run("logs", run_id, "--jsonl", CLICOLOR_FORCE="1").stdout.splitlines()
    for text in (run.stdout, *outputs, *lines):
        json.loads(text)
        assert "\x1b" not in text and "Next:" not in text
    assert len(lines) > 3


def test_columns_have_the_same_place_in_color(box: Box) -> None:
    box.write(SIMPLE)
    box.run("run", "flow.py")
    lines = re.sub(r"\x1b\[\d+m", "", box.run("runs", CLICOLOR_FORCE="1").stdout).splitlines()
    assert lines[0].index("CREATED") == lines[1].index("20", 26)


def test_next_hints(box: Box) -> None:
    box.write(SIMPLE)
    (box.work / "ask").touch()
    waits = box.run("run", "flow.py", ABSENT_TOKEN=TOKEN)
    assert waits.returncode == 75
    [hint] = re.findall(r"^Next: (.*)$", waits.stdout, re.M)
    assert re.fullmatch(r"unop approve ap-\w+ && unop resume [\w-]+", hint)
    for command in hint.split(" && "):
        done = box.run(*command.split()[1:], ABSENT_TOKEN=TOKEN)
    assert done.returncode == 0 and "Next:" not in done.stdout and box.seen == ["POST /v1/items"]
    run_id = hint.split()[-1]
    box.write(SIMPLE + "# changed\n")
    stale = box.run("replay", run_id)
    assert stale.returncode == 1 and f"\nNext: unop replay {run_id} --mode fork --from one\n" in stale.stdout
    box.policy("")
    refused = box.run("run", "flow.py", "--var", "a=1")
    assert refused.returncode == 77 and f"Next:\n  cd {box.work} && unop run flow.py" in refused.stderr and "policy.toml" in refused.stderr


def test_a_changed_file_names_the_step_that_read_it(box: Box) -> None:
    box.write(SIMPLE.replace("return 2", 'return len(ctx.read("data"))'))
    (box.work / "data").write_text("a")
    run_id = json.loads(box.run("run", "flow.py", "--json").stdout)["run_id"]
    (box.work / "data").write_text("b")
    assert f"--mode fork --from two\n" in box.run("replay", run_id).stdout


def test_failed_rollback_hint(box: Box) -> None:
    box.write('''
@wf.undo("broken")
async def broken(ctx, data): raise ValueError("no")

@wf.step("one")
async def one(ctx): await ctx.request("api", "POST", "/v1/items", undo="broken")
''')
    first = box.run("run", "flow.py", "--json", ABSENT_TOKEN=TOKEN)
    result = json.loads(first.stdout)
    if result["state"] == "WAITING_APPROVAL":
        box.run("approve", result["approvals"][0]["approval_id"])
        box.run("resume", result["run_id"], ABSENT_TOKEN=TOKEN)
    text = box.run("rollback", result["run_id"], ABSENT_TOKEN=TOKEN).stdout
    assert "ROLLBACK_FAILED" in text and f"Next: unop resume {result['run_id']}" in text


def dry(box: Box, fixtures: Any = None, *args: str) -> tuple[int, dict[str, Any], str]:
    if fixtures is not None:
        (box.work / "fixtures.json").write_text(json.dumps(fixtures))
        args = ("--fixtures", "fixtures.json", *args)
    before = box.files()
    done = box.run("run", "flow.py", "--dry-run", "--json", *args)
    assert box.files() == before and not box.seen, "a dry run had an effect"
    return done.returncode, json.loads(done.stdout) if done.stdout else {}, done.stderr


def test_a_dry_run_follows_the_flow_and_sends_nothing(box: Box) -> None:
    box.write()
    code, result, _ = dry(box)  # no secret, no model, no server. The example of the schema selects risk = "high"
    assert code == 0 and result["dry_run"] is True and result["output"] == {"skipped": {}}
    fixtures = {f"GET {box.url}/v1/*": {"body": {"items": [1]}}, "agent judge": {
        "calls": [{"tool": "peek"}, {"tool": "note", "args": {"text": "hi"}}], "output": {"risk": "low", "score": 3}},
        "POST *": {"status": 201, "body": {"id": 7}}, "tool peek": {"body": "seen"}, "DELETE *": {}}
    code, result, error = dry(box, fixtures)
    assert code == 0 and result["output"] == {"id": 7} and "no call used the fixture DELETE *" in error
    rows = [(row["status"], row["detail"]) for row in result["trace"]]
    assert ("WOULD_SEND", f"GET {box.url}/v1/items (fixture)") in rows and ("WOULD_SEND", "CALL peek (fixture)") in rows
    assert ("WOULD_ASK", "CALL note (no fixture: empty answer)") in rows and ("WOULD_ASK", f"POST {box.url}/v1/items (fixture)") in rows
    assert not {"LIVE", "ALLOWED", "APPROVED"} & {status for status, detail in rows if not detail.startswith("agent ")}


def test_a_dry_run_shows_a_denial_and_an_undo(box: Box) -> None:
    fail = FLOW.replace("return (await ctx.request(\"api\", \"POST\", \"/v1/items\", undo=\"remove\", json={})).body",
                        "await ctx.request(\"api\", \"POST\", \"/v1/items\", undo=\"remove\", json={}); raise ValueError('late')")
    box.write(fail)
    code, result, _ = dry(box, {"agent *": {"output": {"risk": "low", "score": 1}}, "POST *": {"body": {"id": 9}}})
    details = [f"{row['status']} {row['detail']}" for row in result["trace"]]
    assert code == 1 and any(text.startswith(f"WOULD_SEND DELETE {box.url}/v1/items/9") for text in details) and any("UNDONE" in text for text in details)
    box.write(SIMPLE.replace('"/v1/items"', '"/v2/items"').replace('if Path("ask").exists(): ', ""))
    code, result, _ = dry(box)
    assert code == 1 and any(row["status"] == "BLOCKED" for row in result["trace"])


def test_a_list_fixture_gives_each_answer_in_order(box: Box) -> None:
    box.write('''
@wf.step("pages")
async def pages(ctx):
    found, path = [], "/v1/a"
    while path:
        page = (await ctx.request("api", "GET", path)).body
        found.append(page["n"]); path = page["next"]
    return found
''')
    code, result, _ = dry(box, {"GET *": [{"body": {"n": 1, "next": "/v1/b"}}, {"body": {"n": 2, "next": None}}]})
    assert (code, result["output"]) == (0, [1, 2])


@pytest.mark.parametrize("line", [
    'socket.create_connection(("127.0.0.1", 9))', 'socket.getaddrinfo("example.com", 80)', 'subprocess.run(["touch", "EFFECT"])', 'os.system("touch EFFECT")',
    'Path("EFFECT").touch()', 'open("EFFECT", "w")', 'os.mkdir("EFFECT")', 'os.remove("flow.py")', 'os.rename("flow.py", "EFFECT")', 'open("flow.py", "r+")',
    '__import__("shutil").rmtree(".")', 'os.posix_spawn("/usr/bin/touch", ["touch", "EFFECT"], {})', '__import__("urllib.request").request.urlopen("{url}")'])
def test_a_dry_run_refuses_effects_of_the_workflow_code(box: Box, line: str) -> None:
    line = line.replace("{url}", box.url)
    box.write(f'\n@wf.step("direct")\nasync def direct(ctx):\n    {line}\n')
    code, result, _ = dry(box)
    assert code == 1 and "dry run: the workflow code tried" in result["error"], result
    box.write(f'{line}\n')  # also code outside a step
    code, _, error = dry(box)
    assert code == 1 and "dry run: the workflow code tried" in error


def test_a_dry_run_permits_temporary_files_and_starts_no_plugin(box: Box) -> None:
    box.write('''
@wf.step("work")
async def work(ctx):
    import tempfile
    with tempfile.NamedTemporaryFile("w") as file: file.write("x")
    return await ctx.agent.run("go", tools=["absent__tool"])
''', 'trigger = "absent"\n# session = "absent"')
    (box.work / "hooks.toml").write_text('[[hooks]]\non = "call.before"\nmatch = "*"\ncommand = ["touch", "EFFECT"]\n')
    code, result, _ = dry(box, {"agent work": {"output": "ok", "calls": [{"tool": "absent__tool", "args": {"a": 1}}]}})
    assert (code, result["output"]) == (0, "ok"), result
    assert any("is not run" in row["detail"] for row in result["trace"])


@pytest.mark.parametrize("text", ["[]", "{", '{"GET *": 1}', '{"GET *": []}', '{"GET *": {"boddy": 1}}'])
def test_wrong_fixtures(box: Box, text: str) -> None:
    box.write(SIMPLE)
    (box.work / "f.json").write_text(text)
    done = box.run("run", "flow.py", "--dry-run", "--fixtures", "f.json")
    assert done.returncode == 1 and done.stderr.startswith("unop: --fixtures") and "Traceback" not in done.stderr
    assert box.run("run", "flow.py", "--fixtures", "f.json").returncode == 1


def test_a_dry_run_needs_acceptance_and_no_journal(box: Box) -> None:
    box.write(SIMPLE)
    box.policy("")
    done = box.run("run", "flow.py", "--dry-run")
    assert done.returncode == 77 and "--dry-run" in done.stderr and not (box.work / ".runtime").exists()


def test_examples_for_schemas() -> None:
    schema = {"$defs": {"P": {"type": "object", "required": ["n"], "properties": {"n": {"type": "integer", "minimum": 3}, "x": {}}}},
              "type": "object", "required": ["p", "l", "s", "o"], "properties": {
                  "p": {"$ref": "#/$defs/P"}, "l": {"type": "array", "items": {"enum": ["a", "b"]}, "minItems": 2},
                  "s": {"type": "string", "minLength": 9}, "o": {"anyOf": [{"type": "null"}, {"type": "string"}]}}}
    assert example(schema) == {"p": {"n": 3}, "l": ["a", "a"], "s": "examplexx", "o": None}


def test_each_mark_has_a_tone() -> None:
    assert all(tone in term.TONES for _, tone in term.MARKS.values())
