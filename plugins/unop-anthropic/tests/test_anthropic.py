import asyncio
import json
from typing import Any

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError
from unop.contracts import AgentDone, AgentRequest, AgentSuspended, Json, RunnerCapabilities, ToolCall, ToolSpec
from unop_anthropic import MAX_TURNS, AnthropicRunner

SCHEMA: dict[str, Json] = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"],
                           "additionalProperties": False}
READ = ToolSpec("read_note", {"description": "Read a note.", **SCHEMA}, "read", None)
SAVE = ToolSpec("save_note", SCHEMA, "mutate", "delete_note")


class Result(BaseModel):
    severity: int


def reply(*content: dict[str, Any], stop: str = "end_turn") -> dict[str, Any]:
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": "test-model", "content": list(content),
            "stop_reason": stop, "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 5}}


def text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value}


def call(name: str, call_id: str = "toolu_1") -> dict[str, Any]:
    return {"type": "tool_use", "id": call_id, "name": name, "input": {"text": "hello"}}


THINKING = {"type": "thinking", "thinking": "", "signature": "c2lnbmF0dXJl"}


class Tools:
    def __init__(self) -> None:
        self.calls: list[ToolCall] = []

    async def __call__(self, call: ToolCall) -> Json:
        self.calls.append(call)
        return {"saved": call.args["text"]}


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch, server: Any) -> None:
    monkeypatch.setenv("ANTHROPIC_BASE_URL", server.url)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")


def request(*tools: ToolSpec, output: Any = str) -> AgentRequest:
    return AgentRequest("Save a note.", ["context text"], output, tools, AnthropicRunner().spec("test-model"))


def test_spec() -> None:
    spec = AnthropicRunner().spec(None)
    assert spec.adapter == "anthropic" and spec.model == "claude-opus-5-6"
    assert spec.capabilities == RunnerCapabilities("strict", False, "native")


@pytest.mark.parametrize(("output", "sent", "expected"), [
    (Result, {"severity": 3}, Result(severity=3)), (list[int], [1, 2], [1, 2]), (int, 7, 7)])
def test_typed_output(server: Any, output: Any, sent: Json, expected: Any) -> None:
    server.script = [reply(THINKING, text(json.dumps({"output": sent})))]
    done = asyncio.run(AnthropicRunner().start(request(output=output), Tools()))
    assert isinstance(done, AgentDone)
    assert TypeAdapter(output).validate_python(done.output) == expected
    assert (done.reported_model, done.usage) == ("test-model", {"input_tokens": 10, "output_tokens": 5})
    form = server.requests[0]["output_config"]["format"]
    assert form["type"] == "json_schema" and form["schema"]["additionalProperties"] is False


def test_core_validation_rejects_a_wrong_output(server: Any) -> None:
    server.script = [reply(text('{"output": {"severity": "high"}}'))]
    done = asyncio.run(AnthropicRunner().start(request(output=Result), Tools()))
    assert isinstance(done, AgentDone)
    with pytest.raises(ValidationError):
        TypeAdapter(Result).validate_python(done.output)


def test_suspend_then_resume_in_a_new_runner(server: Any) -> None:
    turn = [THINKING, call("read_note", "toolu_r"), call("save_note", "toolu_s")]
    server.script = [reply(*turn, stop="tool_use"), reply(text("done"))]
    tools = Tools()
    stopped = asyncio.run(AnthropicRunner().start(request(READ, SAVE), tools))
    assert isinstance(stopped, AgentSuspended)
    assert stopped.pending == [ToolCall("toolu_s", "save_note", {"text": "hello"})]
    assert tools.calls == []
    done = asyncio.run(AnthropicRunner().resume(request(READ, SAVE), stopped.continuation, {"toolu_s": True}, tools))
    assert done == AgentDone("done", "test-model", {"input_tokens": 20, "output_tokens": 10})
    assert [made.id for made in tools.calls] == ["toolu_r", "toolu_s"]
    first, second = server.requests
    assert second["messages"][:1] == first["messages"]
    assert second["messages"][1] == {"role": "assistant", "content": turn}  # the thinking block has no change
    assert [item["tool_use_id"] for item in second["messages"][2]["content"]] == ["toolu_r", "toolu_s"]
    assert all(tool["strict"] for tool in first["tools"])
    assert first["tools"][0]["description"] == "Read a note."


def test_a_call_without_approval_does_not_run(server: Any) -> None:
    server.script = [reply(call("save_note"), stop="tool_use"), reply(text("stopped"))]
    tools = Tools()
    stopped = asyncio.run(AnthropicRunner().start(request(SAVE), tools))
    assert isinstance(stopped, AgentSuspended)
    asyncio.run(AnthropicRunner().resume(request(SAVE), stopped.continuation, {"toolu_1": False}, tools))
    assert tools.calls == []
    assert server.requests[1]["messages"][-1]["content"][0]["is_error"] is True


@pytest.mark.parametrize("stop", ["max_tokens", "refusal", "schema_enforcement_failed"])
def test_an_incomplete_reply_runs_no_tool(server: Any, stop: str) -> None:
    server.script = [reply(call("read_note"), stop=stop)]
    tools = Tools()
    with pytest.raises(RuntimeError, match=stop):
        asyncio.run(AnthropicRunner().start(request(READ), tools))
    assert tools.calls == []


def test_a_model_that_does_not_stop_is_stopped(server: Any) -> None:
    server.script = [reply(call("read_note"), stop="tool_use") for _ in range(MAX_TURNS + 1)]
    with pytest.raises(RuntimeError, match="did not finish"):
        asyncio.run(AnthropicRunner().start(request(READ), Tools()))
    assert len(server.requests) == MAX_TURNS


def test_free_keys_are_refused_before_a_request(server: Any) -> None:
    for output in (dict[str, int], dict):
        with pytest.raises(ValueError, match="free keys"):
            asyncio.run(AnthropicRunner().start(request(output=output), Tools()))
    assert server.requests == []


def test_cli_suspends_and_resumes_across_processes(server: Any, project: Any) -> None:
    server.script = [reply(call("save_note"), stop="tool_use"), reply(text('{"output": {"severity": 2}}'))]
    box = project("anthropic", {"ANTHROPIC_BASE_URL": server.url, "ANTHROPIC_API_KEY": "test-key"})
    box.suspend_and_approve()
    assert '"SUCCEEDED"' in box.cli("resume", box.run_id, "--json")
    assert (box.root / "note.txt").read_text() == "hello"
    assert "HIT" in box.cli("replay", box.run_id)
    box.cli("rollback", box.run_id)
    assert not (box.root / "note.txt").exists()
    assert len(server.requests) == 2


def test_cli_rejects_an_output_that_does_not_match(server: Any, project: Any) -> None:
    server.script = [reply(text('{"output": {"severity": "high"}}'))]
    box = project("anthropic", {"ANTHROPIC_BASE_URL": server.url, "ANTHROPIC_API_KEY": "test-key"})
    assert '"FAILED"' in box.cli("run", "workflow.py", "--json", code=1)


def test_directives_after_each_suspension_come_one_time(server: Any) -> None:
    server.script = [reply(call("save_note", "toolu_1"), stop="tool_use"), reply(call("save_note", "toolu_2"), stop="tool_use"),
                     reply(text("done"))]
    tools = Tools()
    state: Any = asyncio.run(AnthropicRunner().start(request(SAVE), tools))
    state = asyncio.run(AnthropicRunner().resume(
        request(SAVE)._replace(steers=["one"]), state.continuation, {"toolu_1": True}, tools))
    asyncio.run(AnthropicRunner().resume(
        request(SAVE)._replace(steers=["one", "two"]), state.continuation, {"toolu_2": True}, tools))
    messages = server.requests[2]["messages"]
    assert [[block.get("text") for block in message["content"][1:]] for message in messages[2::2]] == [["one"], ["two"]]


def test_the_table_sets_the_limits(server: Any) -> None:
    runner = AnthropicRunner(model="mine", max_tokens=99, max_turns=2, timeout_s=5)
    spec = runner.spec(None)
    assert (spec.model, spec.settings) == ("mine", {"max_tokens": 99}) and runner.spec("other").model == "other"
    server.script = [reply(call("read_note"), stop="tool_use") for _ in range(3)]
    with pytest.raises(RuntimeError, match="2 turns"):
        asyncio.run(runner.start(request(READ)._replace(spec=spec), Tools()))
    assert len(server.requests) == 2 and server.requests[0]["max_tokens"] == 99
    with pytest.raises(ValueError, match="more than 0"):
        AnthropicRunner(max_tokens=0)
