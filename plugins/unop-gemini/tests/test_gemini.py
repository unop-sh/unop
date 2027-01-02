import asyncio
import base64
import json
from typing import Any

import pytest
from pydantic import BaseModel, TypeAdapter
from unop.contracts import AgentDone, AgentRequest, AgentSuspended, Json, RunnerCapabilities, ToolCall, ToolSpec
from unop_gemini import MODEL, GeminiRunner as Runner

NAME, REASONS = "gemini", ["MAX_TOKENS", "SAFETY", "MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL"]


def says(text: str, stop: str = "STOP") -> Any:
    return answer([{"text": "a thought", "thought": True}, {"text": text}], stop)


def typed(value: Json) -> Any:
    return says(json.dumps({"output": value}))


def asks(*calls: tuple[str, str], stop: str = "STOP") -> Any:
    parts = [{"functionCall": {"id": call_id, "name": name, "args": {"text": "hello"}}} for name, call_id in calls]
    return answer([parts[0] | {"thoughtSignature": "c2lnbmF0dXJl"}, *parts[1:]], stop)


def answer(parts: Any, stop: str) -> Any:
    return {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": stop}], "modelVersion": "test-model",
            "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 3, "thoughtsTokenCount": 2}}


def schema(sent: Any) -> Any:
    return sent["generationConfig"]["responseJsonSchema"]


def results(sent: Any) -> Any:
    return [(part["functionResponse"].get("id"), json.dumps(part["functionResponse"]["response"])) for part in sent["contents"][-1]["parts"] if "functionResponse" in part]


def kept(sent: Any) -> bool:
    return bool(sent["contents"][1]["parts"][0]["thoughtSignature"] == "c2lnbmF0dXJl")


def flat(sent: Any) -> str:
    return json.dumps(sent["contents"])


def runner(**table: Any) -> Any:
    return Runner(**table)


def ENV(server: Any) -> dict[str, str]:
    return {"GOOGLE_GEMINI_BASE_URL": server.url, "GEMINI_API_KEY": "test-key"}


def CONFIG(server: Any) -> str:
    return ""


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch, server: Any) -> None:
    for name in ("GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_ENTERPRISE", "GOOGLE_CLOUD_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    for name, value in ENV(server).items():
        monkeypatch.setenv(name, value)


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


def test_images_files_and_sounds(server: Any) -> None:
    server.script = [says("red")]
    start(server, request(context=[PNG, "data:audio/wav;base64,AAAA", "data:application/pdf;name=a.pdf;base64,AAAA", "data:text/uri-list,https://example.com/a.png?x=1", "text about data:image/png;base64,AAAA"]))
    parts = server.requests[0]["contents"][0]["parts"]
    assert [part.get("inlineData", part.get("fileData", {})).get("mime_type") for part in parts] == [None, "image/png", "audio/wav", "application/pdf", "image/png", None]
    assert base64.b64decode(parts[1]["inlineData"]["data"], altchars=b"-_") == base64.b64decode("iVBORw0KGgo=") and parts[4]["fileData"]["file_uri"] == "https://example.com/a.png?x=1"


def test_a_call_without_an_id_gets_its_position(server: Any) -> None:
    first = asks(("save_note", ""))
    del first["candidates"][0]["content"]["parts"][0]["functionCall"]["id"]
    server.script = [first, says("done")]
    tools = Tools()
    stopped = start(server, request(SAVE), tools)
    [call] = stopped.pending
    asyncio.run(runner().resume(request(SAVE), stopped.continuation, {call.id: True}, tools))
    assert call.id == "call-2-0" and len(tools.calls) == 1 and results(server.requests[1])[0][0] is None


def test_a_blocked_prompt_fails_the_step(server: Any) -> None:
    server.script = [{"promptFeedback": {"blockReason": "SAFETY"}}]
    with pytest.raises(RuntimeError, match="SAFETY"):
        start(server, request())


def test_vertex_ai_sends_to_the_project(server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from google.auth.credentials import Credentials

    class Token(Credentials):
        def refresh(self, request: Any) -> None:
            self.token = "cloud-token"

    monkeypatch.setattr("google.auth.default", lambda **_: (Token(), None))  # type: ignore[no-untyped-call]  
    monkeypatch.setenv("GOOGLE_VERTEX_BASE_URL", server.url)
    monkeypatch.delenv("GEMINI_API_KEY")
    server.script = [says("hello")]
    mine = Runner(vertexai=True, project="my-project", location="europe-west4")
    assert mine.spec(None).settings["project"] == "my-project"
    assert asyncio.run(mine.start(request(), Tools())).output == "hello"  # type: ignore[union-attr]
    assert "/projects/my-project/locations/europe-west4/publishers/google/models/test-model:generateContent" in server.paths[0]
    with pytest.raises(ValueError, match="vertexai"):
        Runner(project="my-project")
