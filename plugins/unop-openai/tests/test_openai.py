import asyncio
import json
from typing import Any

import pytest
from pydantic import BaseModel
from unop.contracts import AgentDone, AgentRequest, AgentSuspended, Json, RunnerCapabilities, ToolCall, ToolSpec
from unop_openai import OpenAIRunner

SCHEMA: dict[str, Json] = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"],
                           "additionalProperties": False}
READ = ToolSpec("read_note", {"description": "Read a note.", **SCHEMA}, "read", None)
SAVE = ToolSpec("save_note", SCHEMA, "mutate", "delete_note")


class Result(BaseModel):
    severity: int


def reply(*output: dict[str, Any]) -> dict[str, Any]:
    return {"id": "resp_1", "object": "response", "created_at": 0, "model": "test-model", "status": "completed",
            "output": list(output), "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
            "usage": {"input_tokens": 10, "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                      "output_tokens": 5, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 15}}


def text(value: str) -> dict[str, Any]:
    return {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": value, "annotations": []}]}


def call(name: str, value: str = "hello", call_id: str = "call_1", **extra: Any) -> dict[str, Any]:
    return {"type": "function_call", "id": f"fc_{call_id}", "call_id": call_id, "name": name, "status": "completed",
            "arguments": json.dumps({"text": value})} | extra


class Tools:
    def __init__(self) -> None:
        self.calls: list[ToolCall] = []

    async def __call__(self, call: ToolCall) -> Json:
        self.calls.append(call)
        return {"saved": call.args["text"]}


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch, server: Any) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", server.url)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")


def request(runner: OpenAIRunner, *tools: ToolSpec, output: Any = str) -> AgentRequest:
    return AgentRequest("Save a note.", ["context text"], output, tools, runner.spec("test-model"))


def test_spec() -> None:
    spec = OpenAIRunner().spec("test-model")
    assert spec.adapter == "openai" and spec.model == "test-model"
    assert spec.capabilities == RunnerCapabilities("strict", True, "native")


def test_typed_output_and_strict_schema(server: Any) -> None:
    server.script = [reply(text('{"severity": 3}'))]
    runner = OpenAIRunner()
    done = asyncio.run(runner.start(request(runner, output=Result), Tools()))
    assert done == AgentDone(Result(severity=3), "test-model", {"input_tokens": 10, "output_tokens": 5})
    sent = server.requests[0]
    assert sent["text"]["format"]["strict"] is True
    assert [item["content"] for item in sent["input"]] == ["Save a note.", "context text"]


def test_suspend_then_resume_in_a_new_runner(server: Any) -> None:
    server.script = [reply(call("read_note", call_id="call_r"), call("save_note", call_id="call_s")), reply(text("done"))]
    first, tools = OpenAIRunner(), Tools()
    stopped = asyncio.run(first.start(request(first, READ, SAVE), tools))
    assert isinstance(stopped, AgentSuspended)
    assert stopped.pending == [ToolCall("call_s", "save_note", {"text": "hello"})]
    assert "save_note" not in [made.tool for made in tools.calls]
    second = OpenAIRunner()
    done = asyncio.run(second.resume(request(second, READ, SAVE), stopped.continuation, {"call_s": True}, tools))
    assert isinstance(done, AgentDone) and done.output == "done"
    assert [(made.id, made.tool) for made in tools.calls] == [("call_r", "read_note"), ("call_s", "save_note")]
    results = {item["call_id"]: item["output"] for item in server.requests[1]["input"]
               if item.get("type") == "function_call_output"}
    assert json.loads(results["call_s"]) == {"saved": "hello"}


def test_a_call_without_approval_does_not_run(server: Any) -> None:
    server.script = [reply(call("save_note")), reply(text("stopped"))]
    runner, tools = OpenAIRunner(), Tools()
    stopped = asyncio.run(runner.start(request(runner, SAVE), tools))
    assert isinstance(stopped, AgentSuspended)
    asyncio.run(runner.resume(request(runner, SAVE), stopped.continuation, {}, tools))
    assert tools.calls == []


def test_no_application_context_in_the_continuation(server: Any) -> None:
    server.script = [reply(call("save_note"))]
    runner = OpenAIRunner()
    stopped = asyncio.run(runner.start(request(runner, SAVE), Tools()))
    assert isinstance(stopped, AgentSuspended)
    state = json.loads(stopped.continuation)
    assert not state["context"].get("context")
    assert "test-key" not in stopped.continuation.decode()


@pytest.mark.parametrize("code_mode", [False, True])
def test_mutating_tools_permit_direct_calls_only(server: Any, code_mode: bool) -> None:
    server.script = [reply(text("done"))]
    runner = OpenAIRunner(code_mode=code_mode)
    asyncio.run(runner.start(request(runner, READ, SAVE), Tools()))
    sent = {tool.get("name", tool["type"]): tool for tool in server.requests[0]["tools"]}
    assert sent["save_note"]["allowed_callers"] == ["direct"]
    assert sent["read_note"]["description"] == "Read a note."
    assert ("programmatic" in sent["read_note"]["allowed_callers"]) is code_mode
    assert ("programmatic_tool_calling" in sent) is code_mode


def test_a_program_that_calls_a_mutating_tool_is_stopped(server: Any) -> None:
    program = {"type": "program", "id": "prog_1", "call_id": "program_1", "code": "x", "fingerprint": "f"}
    server.script = [reply(program, call("save_note", caller={"type": "program", "caller_id": "program_1"}))]
    runner, tools = OpenAIRunner(code_mode=True), Tools()
    with pytest.raises(Exception, match="save_note"):
        asyncio.run(runner.start(request(runner, READ, SAVE), tools))
    assert tools.calls == []


def test_a_program_call_has_the_program_caller(server: Any) -> None:
    program = {"type": "program", "id": "prog_1", "call_id": "program_1", "code": "x", "fingerprint": "f"}
    server.script = [reply(program, call("read_note", caller={"type": "program", "caller_id": "program_1"})),
                     reply(text("done"))]
    runner, tools = OpenAIRunner(code_mode=True), Tools()
    asyncio.run(runner.start(request(runner, READ), tools))
    assert [made.caller for made in tools.calls] == ["program"]


@pytest.mark.parametrize("error", [ValueError("refused"), type("Stop", (BaseException,), {})("suspend")])
def test_an_error_from_invoke_goes_to_the_kernel(server: Any, error: BaseException) -> None:
    server.script = [reply(call("read_note"))]
    runner = OpenAIRunner()

    async def invoke(_: ToolCall) -> Json:
        raise error

    with pytest.raises(BaseException) as raised:
        asyncio.run(runner.start(request(runner, READ), invoke))
    chain = [raised.value, raised.value.__cause__]
    assert error in chain
    assert isinstance(error, Exception) or raised.value is error


def test_cli_suspends_and_resumes_across_processes(server: Any, project: Any) -> None:
    server.script = [reply(call("save_note")), reply(text('{"severity": 2}'))]
    box = project("openai", {"OPENAI_BASE_URL": server.url, "OPENAI_API_KEY": "test-key"})
    box.suspend_and_approve()
    assert '"SUCCEEDED"' in box.cli("resume", box.run_id, "--json")
    assert (box.root / "note.txt").read_text() == "hello"
    assert "HIT" in box.cli("replay", box.run_id)
    box.cli("rollback", box.run_id)
    assert not (box.root / "note.txt").exists()
    assert len(server.requests) == 2


def test_a_directive_after_the_suspension_comes_after_the_tool_result(server: Any) -> None:
    server.script = [reply(call("save_note", call_id="call_s")), reply(text("done"))]
    runner, tools = OpenAIRunner(), Tools()
    stopped = asyncio.run(runner.start(request(runner, SAVE), tools))
    assert isinstance(stopped, AgentSuspended)
    req = request(runner, SAVE)._replace(steers=["Stop after this note."])
    asyncio.run(runner.resume(req, stopped.continuation, {"call_s": True}, tools))
    sent = server.requests[1]["input"]
    assert sent[-1]["content"] == "Stop after this note." and sent[-2]["type"] == "function_call_output"
