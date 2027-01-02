import asyncio
import base64
import json
import os
import shutil
import socket
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
import unop_acp
from pydantic import BaseModel
from support import HEADER, Crash, MockApi, Sandbox, wait_until
from unop.contracts import AgentDone, AgentRequest, AgentSuspended, Json, ToolCall, ToolSpec
from unop_acp import AcpError, AcpRunner

HARNESS = str(Path(__file__).with_name("harness.py"))
SCHEMA: dict[str, Json] = {"description": "Make an item.", "type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}
CREATE = ToolSpec("create_item", SCHEMA, "mutate", "delete_item")
READ = ToolSpec("read_item", SCHEMA, "read", None)


class Result(BaseModel):
    severity: int


def alive(pid: int) -> bool:
    """A process that ended but that its new parent did not collect is not alive."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    status = Path(f"/proc/{pid}/stat")
    return not status.exists() or status.read_text().rsplit(")", 1)[1].split()[0] != "Z"


class Lab:
    def __init__(self, root: Path, folders: Path) -> None:
        self.root, self.folders = root, folders
        root.mkdir(exist_ok=True)

    def plan(self, **plan: Any) -> list[str]:
        (self.root / "plan.json").write_text(json.dumps(plan))
        return [sys.executable, HARNESS, str(self.root / "plan.json")]

    def log(self, kind: str) -> list[Any]:
        file = self.root / "log.jsonl"
        lines = [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []
        return [value for name, value in lines if name == kind]

    def methods(self) -> list[str]:
        return [message["method"] for message in self.log("got") if "method" in message]

    def pids(self) -> list[int]:
        return [entry["pid"] for entry in self.log("start")] + self.log("child")

    def ended(self) -> bool:
        deadline = time.monotonic() + 5
        while any(map(alive, self.pids())) and time.monotonic() < deadline:
            time.sleep(0.05)
        return not any(map(alive, self.pids()))


@pytest.fixture
def lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Lab]:
    with tempfile.TemporaryDirectory(prefix="acp-", dir="/tmp") as folders:  # tmp_path of macOS is too long for a socket
        monkeypatch.setattr(unop_acp.tempfile, "tempdir", folders)
        yield Lab(tmp_path / "lab", Path(folders))


def runner(lab: Lab, *, timeout_s: float = 20, env: Mapping[str, str] = {}, **plan: Any) -> AcpRunner:
    return AcpRunner(command=lab.plan(**plan), cwd=str(lab.root), timeout_s=timeout_s, env=env)


def request(acp: AcpRunner, *tools: ToolSpec, output: Any = str) -> AgentRequest:
    return AgentRequest("Do the work.", ["context text"], output, tools, acp.spec(None))


class Tools:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Mapping[str, Json]]] = []

    async def __call__(self, call: ToolCall) -> Json:
        self.calls.append((call.tool, call.args))
        return {"made": call.args["name"]}


async def follow(acp: AcpRunner, req: AgentRequest, tools: Any, other: AcpRunner | None = None) -> AgentDone:
    """Approve each mutation. other: the runner of the next process, which has no live harness."""
    result = await acp.start(req, tools)
    while isinstance(result, AgentSuspended):
        result = await (other or acp).resume(req, result.continuation, {call.id: True for call in result.pending}, tools)
    return result


def clean(lab: Lab) -> bool:
    return lab.ended() and not list(lab.folders.iterdir())


# The protocol.


def test_initialization_and_a_read_tool(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOT_LISTED", "x")
    acp, tools = runner(lab, calls=[["read_item", {"name": "a"}]], text="all done", env={"LISTED": "1"}), Tools()
    done = asyncio.run(follow(acp, request(acp, READ), tools))
    assert done == AgentDone("all done", "mock 7", {})  # the text before the tool call is not in the output
    assert tools.calls == [("read_item", {"name": "a"})]
    first, new, prompt = [message for message in lab.log("got") if "method" in message][:3]
    assert first["method"] == "initialize" and first["params"]["protocolVersion"] == 1
    assert first["params"]["clientCapabilities"] == {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}
    [server] = new["params"]["mcpServers"]
    assert new["params"]["cwd"] == str(lab.root) and server["name"] == "unop" and os.path.isabs(server["command"])
    assert "type" not in server and server["env"][0]["value"] not in " ".join(server["args"])
    assert [block["text"] for block in prompt["params"]["prompt"]] == ["Do the work.", "context text"]
    assert [tool["name"] for tool in lab.log("tools")[0]] == ["read_item"]
    assert lab.log("result")[0]["result"] == {"content": [{"type": "text", "text": '{"made": "a"}'}], "isError": False}
    assert not {"NOT_LISTED", "HOME", "PATH"} & set(lab.log("start")[0]["env"]) and "LISTED" in lab.log("start")[0]["env"]
    assert "session/cancel" not in lab.methods() and clean(lab)


def test_a_typed_output_without_tools(lab: Lab) -> None:
    acp = runner(lab, text='```json\n{"output": {"severity": 3}}\n```'[8:-4])
    assert asyncio.run(follow(acp, request(acp, output=int), Tools())).output == {"severity": 3}
    acp = runner(lab, text='{"severity": 4}')
    assert asyncio.run(follow(acp, request(acp, output=Result), Tools())).output == {"severity": 4}
    prompt = [message for message in lab.log("got") if message.get("method") == "session/prompt"][-1]
    assert '"severity"' in prompt["params"]["prompt"][-1]["text"]
    assert lab.log("got")[1]["params"]["mcpServers"] == []


def test_the_harness_waits_for_a_decision_and_continues(lab: Lab) -> None:
    acp, tools = runner(lab, calls=[["create_item", {"name": "a"}], ["create_item", {"name": "b"}]], text="done"), Tools()

    async def go() -> AgentDone:
        req = request(acp, CREATE)
        first = await acp.start(req, tools)
        assert isinstance(first, AgentSuspended) and first.pending[0].args == {"name": "a"} and not tools.calls
        assert b"Do the work" not in first.continuation
        second = await acp.resume(req._replace(steers=["Be quick."]), first.continuation, {first.pending[0].id: True}, tools)
        assert isinstance(second, AgentSuspended)
        last = await acp.resume(req._replace(steers=["Be quick."]), second.continuation, {second.pending[0].id: False}, tools)
        assert isinstance(last, AgentDone)
        return last

    assert asyncio.run(go()).output == "done"
    assert tools.calls == [("create_item", {"name": "a"})]
    texts = [[item["text"] for item in result["result"]["content"]] for result in lab.log("result")]
    assert texts == [['{"made": "a"}', "Be quick."], ['"The user did not approve this call."']]
    assert len(lab.log("start")) == 1 and clean(lab)


@pytest.mark.parametrize("load", [None, True, "lost"])
@pytest.mark.parametrize("forgetful", [False, True])
def test_a_new_process_does_not_repeat_a_mutation(lab: Lab, load: Any, forgetful: bool) -> None:
    calls = [["create_item", {"name": name}] for name in "abc"]
    acp, tools = runner(lab, calls=calls, text="done", load=load, forgetful=forgetful), Tools()

    async def go() -> str:
        req = request(acp, CREATE)
        result = await acp.start(req, tools)
        while isinstance(result, AgentSuspended):
            next_acp = AcpRunner(command=acp.command, cwd=acp.cwd)
            result = await next_acp.resume(req, result.continuation, {result.pending[0].id: True}, tools)
        return str(result.output)

    assert asyncio.run(go()) == "done"
    assert tools.calls == [("create_item", {"name": name}) for name in "abc"]
    assert len(lab.log("start")) == 4 and ("session/load" in lab.methods()) == bool(load)
    texts = [message["params"]["prompt"][0]["text"] for message in lab.log("got") if message.get("method") == "session/prompt"]
    assert texts[1].startswith("The work stopped" if load is True else "Do the work.")
    assert clean(lab)


def test_a_harness_that_does_not_wait_gets_the_result_in_a_new_turn(lab: Lab) -> None:
    acp, tools = runner(lab, calls=[["create_item", {"name": "a"}]], text="done", fault="impatient"), Tools()

    async def go() -> AgentDone:
        req = request(acp, CREATE)
        result = await acp.start(req, tools)
        if isinstance(result, AgentDone):  # the harness cancelled before the runner read the call: no effect
            return result
        while lab.log("impatient") == []:
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)
        last = await acp.resume(req, result.continuation, {result.pending[0].id: True}, tools)
        assert isinstance(last, AgentDone) and tools.calls == [("create_item", {"name": "a"})]
        assert lab.methods().count("session/prompt") == 2
        return last

    assert asyncio.run(go()).output == "done"
    assert len(tools.calls) <= 1 and clean(lab)


def test_the_runner_refuses_each_request_for_the_harness_itself(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    acp = runner(lab, fault="permission", text="done")
    assert asyncio.run(follow(acp, request(acp), Tools())).output == "done"
    replies = {message["id"]: message for message in lab.log("got") if "method" not in message}
    assert replies["p1"]["result"] == {"outcome": {"outcome": "selected", "optionId": "no"}}
    assert replies["p2"]["error"]["code"] == replies["p3"]["error"]["code"] == -32601
    assert "unop refused" in capsys.readouterr().err


@pytest.mark.parametrize("fault, message", [
    ({"version": 2}, "does not support version 1"), ({"fault": "exit"}, "exit code 3"), ({"fault": "bad json"}, "not a JSON-RPC message"),
    ({"fault": "long line"}, "too large"), ({"fault": "flood"}, "characters of output"), ({"fault": "structure"}, "wrong structure"),
    ({"fault": "sign in"}, "error -32000: Authentication required"), ({"stop": "refusal"}, "usable output: refusal"),
    ({"stop": "invented"}, "unknown reason"), ({"fault": "no tools"}, "did not connect"),
])
def test_a_protocol_error_ends_the_harness(lab: Lab, fault: dict[str, Any], message: str) -> None:
    acp = runner(lab, **fault)
    with pytest.raises(AcpError, match=message) as caught:
        asyncio.run(follow(acp, request(acp, READ), Tools()))
    assert "Do the work" not in str(caught.value) and clean(lab)


def test_a_timeout_and_a_cancel_end_the_process_group(lab: Lab) -> None:
    acp = runner(lab, fault="hang", timeout_s=2)
    with pytest.raises(AcpError, match="in 2 s"):
        asyncio.run(follow(acp, request(acp), Tools()))
    assert lab.methods()[-1] == "session/cancel" and lab.log("end") and clean(lab)

    async def stop() -> None:
        stubborn = runner(lab, fault="stubborn")
        task = asyncio.create_task(stubborn.start(request(stubborn, READ), Tools()))
        while not lab.log("child"):
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(asyncio.all_tasks()) == 1

    begin = time.monotonic()
    asyncio.run(stop())
    assert time.monotonic() - begin < 10 and len(lab.pids()) == 3 and clean(lab)


def test_an_error_of_invoke_goes_to_the_harness_and_out(lab: Lab) -> None:
    acp = runner(lab, calls=[["read_item", {"name": "a"}]])

    async def refuse(call: ToolCall) -> Json:
        raise RuntimeError("the policy refused")

    with pytest.raises(RuntimeError, match="the policy refused"):
        asyncio.run(follow(acp, request(acp, READ), refuse))
    assert lab.log("result")[0]["result"]["isError"] is True
    assert lab.methods()[-1] == "session/cancel" and clean(lab)


def test_a_secret_of_the_harness_does_not_come_back(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HARNESS_KEY", "very-private")
    acp = runner(lab, env={"PRIVATE": "env://HARNESS_KEY"}, leak=True, text="key ")
    assert asyncio.run(follow(acp, request(acp), Tools())).output == "key [REDACTED]"
    monkeypatch.delenv("HARNESS_KEY")
    with pytest.raises(LookupError, match="env://HARNESS_KEY"):
        asyncio.run(follow(acp, request(acp), Tools()))


def test_the_tool_socket_needs_the_secret(lab: Lab) -> None:
    acp = runner(lab, calls=[["create_item", {"name": "a"}]])

    async def go() -> None:
        await acp.start(request(acp, CREATE), Tools())
        [folder] = lab.folders.iterdir()
        assert folder.stat().st_mode & 0o777 == 0o700 and (folder / "s").stat().st_mode & 0o777 == 0o600
        reader, writer = await asyncio.open_unix_connection(folder / "s")
        writer.write(b'wrong\n{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}\n')
        assert await reader.read() == b""
        writer.close()

    asyncio.run(go())
    assert clean(lab)


def test_the_official_mcp_client_can_use_the_tools(lab: Lab) -> None:
    mcp = pytest.importorskip("mcp")
    acp, tools = runner(lab), Tools()

    async def go() -> Any:
        session = unop_acp._Session(acp, [READ])
        try:
            await session.open()
            session._turn = asyncio.get_running_loop().create_future()
            [server] = lab.log("got")[1]["params"]["mcpServers"]
            parameters = mcp.StdioServerParameters(command=server["command"], args=server["args"], env={item["name"]: item["value"] for item in server["env"]})
            async with mcp.Client(mcp.stdio_client(parameters)) as client:
                assert [tool.name for tool in (await client.list_tools()).tools] == ["read_item"]
                call = asyncio.create_task(client.call_tool("read_item", {"name": "a"}))
                made = await session.calls.get()
                assert made and await session.answer(made.id, await tools(made))
                return (await call).content[0].text
        finally:
            await session.close()

    assert asyncio.run(go()) == '{"made": "a"}'


def test_a_harness_on_a_unix_socket(lab: Lab) -> None:
    path = lab.folders / "h"
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path))
        server.listen()

        async def go() -> AgentDone:
            acp = AcpRunner(socket=str(path), cwd=str(lab.root))
            task = asyncio.create_task(follow(acp, request(acp, READ), Tools()))
            link, _ = await asyncio.to_thread(server.accept)
            with link:
                process = await asyncio.create_subprocess_exec(*lab.plan(calls=[["read_item", {"name": "a"}]], text="done"), stdin=link, stdout=link)
            done = await task
            assert await asyncio.wait_for(process.wait(), 5) == 0  # the end of the connection ends this harness
            return done

        assert asyncio.run(go()).output == "done"


@pytest.mark.skipif(not shutil.which("bwrap"), reason="this test needs Bubblewrap")
def test_the_sandbox_of_the_readme(lab: Lab, tmp_path: Path) -> None:
    private, visible = tmp_path / "private", tmp_path / "visible"
    private.mkdir(), visible.mkdir()
    bridge = visible / "bridge.py"
    bridge.write_bytes(Path(unop_acp.__file__).with_name("bridge.py").read_bytes())
    (private / "policy.toml").write_text("x")
    inner = lab.plan(calls=[["read_item", {"name": "a"}]], text="done", look=str(private))
    shutil.copy(HARNESS, visible)
    box = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/home", "--tmpfs", str(private),
           "--bind", str(lab.root), str(lab.root), "--unshare-pid", "--die-with-parent"]
    acp = AcpRunner(command=[*box, "/usr/bin/python3", str(visible / "harness.py"), inner[2]], cwd=str(lab.root),
                    bridge=["/usr/bin/python3", "-I", str(bridge)], timeout_s=20)
    tools = Tools()
    assert asyncio.run(follow(acp, request(acp, READ), tools)).output == "done"
    assert tools.calls == [("read_item", {"name": "a"})] and lab.log("look") == [[]]


@pytest.mark.parametrize("settings, message", [
    ({}, "set command or socket"), ({"command": ["x"], "socket": "/s", "cwd": "/"}, "set command or socket"),
    ({"command": "x --acp", "cwd": "/"}, "list of texts"), ({"command": ["x"]}, "absolute path"),
    ({"socket": "/s", "cwd": "/", "env": {"A": "b"}}, "no effect"), ({"command": ["x"], "cwd": "/", "timeout_s": 0}, "timeout_s"),
    ({"command": ["x"], "cwd": "/", "timeout_s": float("nan")}, "timeout_s"),
])
def test_wrong_settings(settings: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        AcpRunner(**settings)


def test_a_model_and_an_unknown_reference_are_refused(lab: Lab) -> None:
    acp = runner(lab, env={"A": "vault://x"})
    with pytest.raises(ValueError, match="env A: use"):
        asyncio.run(acp.start(request(acp), Tools()))
    with pytest.raises(ValueError, match="no model names"):
        asyncio.run(acp.start(request(acp)._replace(spec=acp.spec("big")), Tools()))
    assert not lab.log("start")


# Complete runs: unop run, a real policy, approvals, resume, rollback, and kill.

FLOW = '''
import json, urllib.request

@wf.tool(risk="mutate", undo="delete_item")
async def create_item(ctx, name: str):
    """Make an item."""
    ctx.record_undo({{"id": name}})
    urllib.request.urlopen(urllib.request.Request("{url}/v1/items", json.dumps({{"name": name}}).encode(), {{"Idempotency-Key": ctx.call_id}}))
    return {{"id": name}}

@wf.step("work")
async def work(ctx) -> str:
    return await ctx.agent.run("private prompt", tools=["create_item"])
'''


class Box(Sandbox):
    def prepare(self, lab: Lab, *, tools: str = '"create_item"', **plan: Any) -> None:
        text = HEADER.format(url=self.api.url, extra="") + FLOW.format(url=self.api.url)
        self.workflow.write_text(text.replace("# tools = ", '# runner = "acp"\n# tools = ', 1))
        self.accept()
        self.allow()
        self.policy.write_text(self.policy.read_text().replace('tools = ["create_item"]', f"tools = [{tools}]")
                               + f"[plugins.acp]\ncommand = {json.dumps(lab.plan(**plan))}\ncwd = {json.dumps(str(lab.root))}\n")


@pytest.fixture
def box(tmp_path: Path) -> Any:
    api = MockApi()
    yield Box(tmp_path, api)
    api.close()


CALLS = [["create_item", {"name": name}] for name in "ab"]


@pytest.mark.parametrize("plan", [{}, {"load": True}, {"forgetful": True}])
def test_approval_resume_and_rollback(box: Box, lab: Lab, plan: dict[str, Any]) -> None:
    box.prepare(lab, calls=CALLS, text="made both", **plan)
    first = box.run()
    run_id = box.run_id()
    assert box.state(run_id) == "WAITING_APPROVAL", first
    assert box.api.applied == [] and lab.ended() and "session/cancel" in lab.methods()
    assert len(box.rows("SELECT * FROM approvals")) == 1
    [saved] = box.rows("SELECT continuation FROM step_attempts")
    assert b"private prompt" not in base64.b64decode(json.loads(saved["continuation"])["data"])
    assert "private prompt" not in first.out + first.err
    assert box.finish(run_id) == "SUCCEEDED"
    assert box.api.applied == ["a", "b"]
    assert [row["state"] for row in box.calls(run_id)] == ["APPLIED", "APPLIED"]
    assert json.loads(box.rows("SELECT output FROM step_attempts")[0]["output"]) == "made both"
    assert box.cli("rollback", run_id).code == 0, box.state(run_id)
    assert box.api.deleted == ["b", "a"] and lab.ended()


@pytest.mark.parametrize("after", ["APPLIED", "DISPATCHED"])
def test_a_crash_of_unop_does_not_repeat_a_mutation(box: Box, lab: Lab, after: str) -> None:
    box.prepare(lab, calls=CALLS, forgetful=True)
    box.run()
    run_id = box.run_id()
    box.decide_all()
    old = "DISPATCHED" if after == "APPLIED" else "WAITING_APPROVAL"
    assert box.cli("resume", run_id, "--json", crash=Crash("set_call", old, after, "after")).code != 0
    assert box.api.applied == (["a"] if after == "APPLIED" else [])
    box.cli("resume", run_id, "--json")
    if after == "APPLIED":
        assert box.finish(run_id) == "SUCCEEDED" and box.api.applied == ["a", "b"]
    else:
        assert box.state(run_id) == "NEEDS_OPERATOR" and box.api.applied == []
    assert lab.ended()


def test_a_denial_ends_the_run_without_an_effect(box: Box, lab: Lab) -> None:
    box.prepare(lab, calls=CALLS)
    box.run()
    run_id = box.run_id()
    assert box.finish(run_id, "--deny") == "FAILED"
    assert box.api.hits == [] and lab.ended()


def test_the_policy_refuses_a_tool(box: Box, lab: Lab) -> None:
    box.prepare(lab, tools="", calls=CALLS)
    result = box.run()
    assert box.state(box.run_id()) == "FAILED" and result.code != 0
    assert box.api.hits == [] and [row["state"] for row in box.calls(box.run_id())] == ["DENIED"]
    assert lab.log("result")[0]["result"]["isError"] is True and lab.ended()


def test_kill_ends_the_harness(box: Box, lab: Lab) -> None:
    box.prepare(lab, fault="stubborn")
    process = box.popen()
    try:
        wait_until(lambda: lab.log("child"), process)
        assert box.cli("kill", box.run_id()).code == 0
        process.communicate(timeout=20)
    finally:
        process.kill()
    assert box.state(box.run_id()) == "FAILED" and "session/cancel" in lab.methods() and lab.ended()


def test_a_dry_run_does_not_start_the_harness(box: Box, lab: Lab) -> None:
    box.prepare(lab, calls=CALLS)
    (box.work / "fixtures.json").write_text("{}")
    assert "Traceback" not in box.cli("run", str(box.workflow), "--dry-run", "--fixtures", str(box.work / "fixtures.json")).err
    assert lab.log("start") == []


def test_a_harness_that_cannot_start_names_its_setting(lab: Lab, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    good = lab.plan()
    for command, cwd, message in ((["/no/harness"], str(lab.root), "cannot start the harness /no/harness"), (good, "/no/folder", "cwd = /no/folder")):
        acp = AcpRunner(command=command, cwd=cwd)
        with pytest.raises(AcpError, match=message):
            asyncio.run(acp.start(request(acp, READ), Tools()))
        assert clean(lab)
    acp = AcpRunner(socket="/no/socket", cwd=str(lab.root))
    with pytest.raises(AcpError, match="no connection to the socket /no/socket"):
        asyncio.run(acp.start(request(acp, READ), Tools()))
    deep = tmp_path / ("d" * 120)
    deep.mkdir()
    monkeypatch.setattr(unop_acp.tempfile, "tempdir", str(deep))
    acp = AcpRunner(command=good, cwd=str(lab.root))
    with pytest.raises(AcpError, match="Set TMPDIR to a shorter path"):
        asyncio.run(acp.start(request(acp, READ), Tools()))
    assert not list(deep.iterdir())
