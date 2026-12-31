import asyncio
import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from pydantic import BaseModel, TypeAdapter
from unop.contracts import AgentDone, AgentRequest, AgentSuspended, Json, RunnerCapabilities, ToolCall, ToolSpec
import grpc  # type: ignore[import-untyped]
from unop_xai import MODEL, XaiRunner as Runner
from xai_sdk.chat import chat_pb2  # type: ignore[import-untyped]
from xai_sdk.proto import chat_pb2_grpc, sample_pb2  # type: ignore[import-untyped]

NAME, REASONS = "xai", [sample_pb2.REASON_MAX_LEN, sample_pb2.REASON_MAX_CONTEXT, sample_pb2.REASON_TIME_LIMIT, 0]
STOP, CALLS = sample_pb2.REASON_STOP, sample_pb2.REASON_TOOL_CALLS


class XaiServer:
    """The chat service with gRPC on the loopback interface. The SDK sends the key over a local channel only for the name localhost."""

    def __init__(self) -> None:
        self.script: list[Any] = []
        self.requests: list[Any] = []
        self.keys: list[str] = []
        server = self

        class Service(chat_pb2_grpc.ChatServicer):  # type: ignore[misc]
            def GetCompletion(self, sent: Any, context: Any) -> Any:
                server.requests.append(sent)
                server.keys.append(dict(context.invocation_metadata()).get("authorization", ""))
                return server.script.pop(0)

        self.grpc = grpc.server(ThreadPoolExecutor(4))
        chat_pb2_grpc.add_ChatServicer_to_server(Service(), self.grpc)
        self.host = f"localhost:{self.grpc.add_secure_port('localhost:0', grpc.local_server_credentials())}"
        self.grpc.start()


@pytest.fixture
def server() -> Iterator[XaiServer]:
    model = XaiServer()
    yield model
    model.grpc.stop(None)


def says(text: str, stop: int = STOP) -> Any:
    return answer(stop, content=text, reasoning_content="hm")


def typed(value: Json) -> Any:
    return says(json.dumps({"output": value}))


def asks(*calls: tuple[str, str], stop: int = CALLS, kind: int = chat_pb2.TOOL_CALL_TYPE_CLIENT_SIDE_TOOL) -> Any:
    return answer(stop, encrypted_content="sealed", tool_calls=[chat_pb2.ToolCall(id=call_id, type=kind, function=chat_pb2.FunctionCall(name=name, arguments='{"text": "hello"}')) for name, call_id in calls])


def answer(stop: int, **message: Any) -> Any:
    made = chat_pb2.CompletionMessage(role=chat_pb2.ROLE_ASSISTANT, **message)
    return chat_pb2.GetChatCompletionResponse(id="1", model="test-model", outputs=[chat_pb2.CompletionOutput(index=0, finish_reason=stop, message=made)],
                                              usage={"prompt_tokens": 10, "completion_tokens": 3, "reasoning_tokens": 2, "total_tokens": 15})


def schema(sent: Any) -> Any:
    assert sent.response_format.format_type == chat_pb2.FORMAT_TYPE_JSON_SCHEMA
    return json.loads(sent.response_format.schema)


def results(sent: Any) -> Any:
    return [(message.tool_call_id, message.content[0].text) for message in sent.messages if message.role == chat_pb2.ROLE_TOOL]


def kept(sent: Any) -> bool:
    return bool(sent.messages[1].encrypted_content == "sealed" and len(sent.messages[1].tool_calls) == 2)


def flat(sent: Any) -> str:
    return str(sent.messages)


def ENV(server: Any) -> dict[str, str]:
    return {"XAI_API_KEY": "test-key"}


def CONFIG(server: Any) -> str:
    return f'# [tool.unop.plugins.xai]\n# api_host = "{server.host}"\n'


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch, server: Any) -> None:
    global address
    address = server.host
    monkeypatch.setenv("XAI_API_KEY", "test-key")


address = ""


def runner(**table: Any) -> Any:
    return Runner(api_host=address, **table)


SCHEMA: dict[str, Json] = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"], "additionalProperties": False}
READ = ToolSpec("read_note", {"description": "Read a note.", **SCHEMA}, "read", None)
SAVE = ToolSpec("save_note", SCHEMA, "mutate", "delete_note")
PNG = "data:image/png;base64,iVBORw0KGgo="


class Result(BaseModel):
    severity: int


class Tools:
    def __init__(self) -> None:
        self.calls: list[ToolCall] = []

    async def __call__(self, call: ToolCall) -> Json:
        self.calls.append(call)
        return {"saved": call.args["text"]}


def request(*tools: ToolSpec, output: Any = str, context: Any = ("context text",)) -> AgentRequest:
    return AgentRequest("Save a note.", context, output, tools, runner().spec("test-model"))


def start(server: Any, req: AgentRequest, tools: Any = None) -> Any:
    return asyncio.run(runner().start(req, tools or Tools()))


def test_spec() -> None:
    spec = runner().spec(None)
    assert (spec.adapter, spec.model) == (NAME, MODEL) and spec.capabilities == RunnerCapabilities("strict", False, "native")
    assert "test-key" not in repr(spec)
    wrong: Any
    for wrong in ({"max_tokens": 0}, {"max_turns": 0}, {"timeout_s": 0}):
        with pytest.raises(ValueError, match="more than 0"):
            Runner(**wrong)


@pytest.mark.parametrize(("output", "sent", "expected"), [(Result, {"severity": 3}, Result(severity=3)), (list[int], [1, 2], [1, 2]), (int, 7, 7)])
def test_typed_output(server: Any, output: Any, sent: Json, expected: Any) -> None:
    server.script = [says(json.dumps({"output": sent}))]
    done = start(server, request(output=output))
    assert TypeAdapter(output).validate_python(done.output) == expected
    assert (done.reported_model, done.usage) == ("test-model", {"input_tokens": 10, "output_tokens": 5})
    assert schema(server.requests[0])["required"] == ["output"]


def test_suspend_then_resume_in_a_new_runner(server: Any) -> None:
    server.script = [asks(("read_note", "id_r"), ("save_note", "id_s")), says("done")]
    tools = Tools()
    stopped = start(server, request(READ, SAVE), tools)
    assert isinstance(stopped, AgentSuspended) and tools.calls == []
    assert stopped.pending == [ToolCall("id_s", "save_note", {"text": "hello"})]
    assert b"test-key" not in stopped.continuation
    done = asyncio.run(runner().resume(request(READ, SAVE), stopped.continuation, {"id_s": True}, tools))
    assert done == AgentDone("done", "test-model", {"input_tokens": 20, "output_tokens": 10})
    assert [made.id for made in tools.calls] == ["id_r", "id_s"]
    assert [found[0] for found in results(server.requests[1])] == ["id_r", "id_s"]
    assert all("hello" in found[1] for found in results(server.requests[1]))
    assert kept(server.requests[1])


@pytest.mark.parametrize("decisions", [{}, {"id_s": False}, {"other": True}, {"id_s": None}, {"id_s": 1}, {"id_s": "yes"}])
def test_a_change_needs_an_explicit_yes(server: Any, decisions: Any) -> None:
    server.script = [asks(("save_note", "id_s")), says("stopped")]
    tools = Tools()
    stopped = start(server, request(SAVE), tools)
    asyncio.run(runner().resume(request(SAVE), stopped.continuation, decisions, tools))
    assert tools.calls == [] and "did not approve" in results(server.requests[1])[0][1]


def test_an_unknown_tool_never_runs(server: Any) -> None:
    server.script = [asks(("delete_all", "id_x")), says("stopped")]
    tools = Tools()
    done = start(server, request(READ), tools)
    assert done.output == "stopped" and tools.calls == [] and "no tool" in results(server.requests[1])[0][1]


def test_two_calls_with_one_id_are_refused(server: Any) -> None:
    server.script = [asks(("save_note", "same"), ("save_note", "same"))]
    with pytest.raises(RuntimeError, match="same ID"):
        start(server, request(SAVE))


@pytest.mark.parametrize("reason", REASONS)
def test_an_incomplete_reply_runs_no_tool(server: Any, reason: Any) -> None:
    server.script = [asks(("read_note", "id_r"), stop=reason)]
    tools = Tools()
    with pytest.raises(RuntimeError, match="without a usable output"):
        start(server, request(READ), tools)
    assert tools.calls == []


def test_a_model_that_does_not_stop_is_stopped(server: Any) -> None:
    server.script = [asks(("read_note", f"id_{number}")) for number in range(3)]
    with pytest.raises(RuntimeError, match="2 turns"):
        asyncio.run(runner(max_turns=2).start(request(READ), Tools()))
    assert len(server.requests) == 2


def test_directives_after_each_suspension_come_one_time(server: Any) -> None:
    server.script = [asks(("save_note", "id_1")), asks(("save_note", "id_2")), says("done")]
    tools = Tools()
    state = start(server, request(SAVE), tools)
    state = asyncio.run(runner().resume(request(SAVE)._replace(steers=["first word"]), state.continuation, {"id_1": True}, tools))
    asyncio.run(runner().resume(request(SAVE)._replace(steers=["first word", "second word"]), state.continuation, {"id_2": True}, tools))
    last = flat(server.requests[2])
    assert last.count("first word") == 1 and last.count("second word") == 1 and last.index("first word") < last.index("second word")


def test_cli_suspends_and_resumes_across_processes(server: Any, project: Any) -> None:
    server.script = [asks(("save_note", "id_s")), typed({"severity": 2})]
    box = project(NAME, ENV(server), CONFIG(server))
    box.suspend_and_approve()
    assert '"SUCCEEDED"' in box.cli("resume", box.run_id, "--json")
    assert (box.root / "note.txt").read_text() == "hello"
    assert "HIT" in box.cli("replay", box.run_id)
    box.cli("rollback", box.run_id)
    assert not (box.root / "note.txt").exists() and len(server.requests) == 2
    assert b"test-key" not in (box.root / ".runtime/journal.db").read_bytes()


def test_cli_rejects_an_output_that_does_not_match(server: Any, project: Any) -> None:
    server.script = [typed({"severity": "high"})]
    assert '"FAILED"' in project(NAME, ENV(server), CONFIG(server)).cli("run", "workflow.py", "--json", code=1)


def test_images_and_files(server: Any) -> None:
    server.script = [says("red")]
    start(server, request(context=[PNG, "data:application/pdf;name=a%20b.pdf;base64,AAAA", "data:text/uri-list,https://example.com/a.png", "text"]))
    [message] = server.requests[0].messages
    assert [part.WhichOneof("content") for part in message.content] == ["text", "image_url", "file", "image_url", "text"]
    assert message.content[1].image_url.image_url == PNG and message.content[3].image_url.image_url == "https://example.com/a.png"
    assert (message.content[2].file.filename, message.content[2].file.data) == ("a b.pdf", bytes(3)) and server.keys == ["Bearer test-key"]


def test_a_tool_of_the_server_stops_the_step(server: Any) -> None:
    server.script = [asks(("read_note", "id_r"), kind=chat_pb2.TOOL_CALL_TYPE_MCP_TOOL)]
    tools = Tools()
    with pytest.raises(RuntimeError, match="did not give"):
        start(server, request(READ), tools)
    assert tools.calls == []
