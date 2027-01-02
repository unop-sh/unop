import asyncio
import json
from typing import Any

import pytest
from pydantic import BaseModel, TypeAdapter
from unop.contracts import AgentDone, AgentRequest, AgentSuspended, Json, RunnerCapabilities, ToolCall, ToolSpec
from unop.contracts import BlockedRequest, Request
from unop_cohere import MODEL, Citation, Cited, CohereDriver
from unop_cohere import CohereRunner as Runner

NAME, REASONS = "cohere", ["MAX_TOKENS", "ERROR", "TIMEOUT"]


def says(text: str, stop: str = "COMPLETE", **more: Any) -> Any:
    return answer({"content": [{"type": "thinking", "thinking": "hm"}, {"type": "text", "text": text}]} | more, stop)


def typed(value: Json) -> Any:  # with tools, the final answer is a tool call
    return answer({"tool_calls": [{"id": "id_f", "type": "function", "function": {"name": "final_answer", "arguments": json.dumps({"output": value})}}]}, "TOOL_CALL")


def asks(*calls: tuple[str, str], stop: str = "TOOL_CALL") -> Any:
    return answer({"tool_plan": "I will save it.", "tool_calls": [{"id": call_id, "type": "function", "function": {"name": name, "arguments": '{"text": "hello"}'}} for name, call_id in calls]}, stop)


def answer(message: Any, stop: str) -> Any:
    return {"id": "1", "finish_reason": stop, "message": {"role": "assistant"} | message, "usage": {"tokens": {"input_tokens": 10, "output_tokens": 5}}}


def schema(sent: Any) -> Any:
    return sent["response_format"]["json_schema"]


def results(sent: Any) -> Any:
    return [(message["tool_call_id"], json.dumps(message["content"])) for message in sent["messages"] if message["role"] == "tool"]


def kept(sent: Any) -> bool:
    return bool(sent["messages"][1]["tool_plan"] == "I will save it." and sent["strict_tools"] is True)


def flat(sent: Any) -> str:
    return json.dumps(sent["messages"])


def ENV(server: Any) -> dict[str, str]:
    return {"CO_API_KEY": "test-key"}


def CONFIG(server: Any) -> str:
    return f'# [tool.unop.plugins.cohere]\n# base_url = "{server.url}"\n'


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch, server: Any) -> None:
    global address
    address = server.url
    monkeypatch.setenv("CO_API_KEY", "test-key")


address = ""


def runner(**table: Any) -> Any:
    return Runner(base_url=address, **table)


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


def test_a_cited_answer_names_the_context_item(server: Any) -> None:
    server.script = [says("Refunds take 5 days.", citations=[{"start": 13, "end": 19, "text": "5 days", "sources": [{"type": "document", "id": "2", "document": {"text": "x"}}]}])]
    done = start(server, request(output=Cited, context=["The sky is blue.", "A refund takes 5 days.", PNG]))
    answer = Cited.model_validate(done.output)
    assert answer.text == "Refunds take 5 days." and answer.citations == [Citation(start=13, end=19, text="5 days", sources=["2"])]
    sent = server.requests[0]
    assert sent["documents"] == [{"id": "1", "data": {"text": "The sky is blue."}}, {"id": "2", "data": {"text": "A refund takes 5 days."}}]
    assert [part["type"] for part in sent["messages"][0]["content"]] == ["text", "image_url"] and "response_format" not in sent


def test_a_final_answer_together_with_a_call_waits(server: Any) -> None:
    both = asks(("read_note", "id_r"), ("final_answer", "id_f"))
    server.script = [both, typed({"severity": 4})]
    done = start(server, request(READ, output=Result))
    assert done.output == {"severity": 4} and "Call this alone" in results(server.requests[1])[1][1]
    assert server.requests[0]["tool_choice"] == "REQUIRED" and "response_format" not in server.requests[0]


def test_a_document_that_the_model_cannot_read_and_free_keys_are_refused(server: Any) -> None:
    with pytest.raises(ValueError, match="images and text"):
        start(server, request(context=["data:application/pdf;base64,AAAA"]))
    with pytest.raises(ValueError, match="free keys"):
        start(server, request(output=dict[str, int]))
    assert server.requests == []


def ask(server: Any, op: str, model: str = "test-model", secret: str = "test-key", **args: Any) -> Any:
    driver = CohereDriver()
    req = driver.canonicalize(Request("co", op, f"{server.url}/{model}", args))
    assert driver.classify(req) == "read"
    return asyncio.run(driver.send(req, secret, "key", 5))


def test_rerank_and_embed(server: Any) -> None:
    server.script = [{"id": "r1", "results": [{"index": 1, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.1}]},
                     {"id": "e1", "response_type": "embeddings_by_type", "embeddings": {"float": [[0.1, 0.2], [0.3, 0.4]]}, "texts": ["a", "b"]}]
    ranked = ask(server, "rerank", query="refund", documents=["sky", "money"], top_n=2)
    assert ranked.body["results"] == [{"index": 1, "score": 0.9, "text": "money"}, {"index": 0, "score": 0.1, "text": "sky"}]
    made = ask(server, "EMBED", texts=["a", "b"], input_type="search_document")
    assert made.body == {"model": "test-model", "vectors": [[0.1, 0.2], [0.3, 0.4]]} and server.paths == ["/v2/rerank", "/v2/embed"]
    assert server.requests[0]["model"] == "test-model"


def test_a_wrong_answer_and_an_error_give_no_result_and_no_key(server: Any) -> None:
    server.script = [{"id": "r1", "results": [{"index": 7, "relevance_score": 0.9}]}, {"id": "e1", "response_type": "embeddings_by_type", "embeddings": {"float": [[0.1]]}, "texts": ["a", "b"]},
                     (401, {"message": "wrong key test-key"})]
    assert ask(server, "RERANK", query="q", documents=["a"]).effect == "none"
    assert ask(server, "EMBED", texts=["a", "b"], input_type="search_document").effect == "none"
    refused = ask(server, "RERANK", query="q", documents=["a"])
    assert (refused.effect, refused.status) == ("none", 401) and "wrong key" in refused.body and "test-key" not in refused.body


@pytest.mark.parametrize(("target", "op", "args"), [
    ("http://api.example.com/m", "RERANK", {"query": "q", "documents": ["a"]}), ("https://api.example.com/a/b", "RERANK", {"query": "q", "documents": ["a"]}),
    ("https://api.example.com/m", "CHAT", {}), ("https://api.example.com/m", "RERANK", {"query": "q"}), ("https://api.example.com/m", "RERANK", {"query": "q", "documents": []}),
    ("https://api.example.com/m", "EMBED", {"texts": ["a"], "input_type": "x", "stream": True})])
def test_wrong_requests_are_refused(target: str, op: str, args: Any) -> None:
    with pytest.raises(BlockedRequest):
        CohereDriver().canonicalize(Request("co", op, target, args))
