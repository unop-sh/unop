import asyncio
import json
import subprocess
import sys
from typing import Any

import pytest
from pydantic import BaseModel
from unop.contracts import AgentDone, AgentRequest, AgentSuspended, Json, RunnerCapabilities, ToolCall, ToolSpec
from unop_openai_compat import MAX_TURNS, OpenAICompatRunner, _wait

SCHEMA: dict[str, Json] = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}
READ = ToolSpec("read_note", {"description": "Read a note.", **SCHEMA}, "read", None)


class Result(BaseModel):
    severity: int


def reply(content: str | None = None, *calls: dict[str, Any], finish: str = "stop") -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = list(calls)
    return {"model": "served-model", "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5}}


def call(name: str, value: str = "hello") -> dict[str, Any]:
    return {"id": "call_1", "type": "function", "function": {"name": name, "arguments": json.dumps({"text": value})}}


class Tools:
    def __init__(self) -> None:
        self.calls: list[ToolCall] = []

    async def __call__(self, call: ToolCall) -> Json:
        self.calls.append(call)
        return {"text": "stored"}


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch, server: Any) -> None:
    monkeypatch.setenv("OPENAI_COMPAT_BASE_URL", f"{server.url}/v1")
    monkeypatch.setenv("OPENAI_COMPAT_API_KEY", "test-key")


def request(*tools: ToolSpec, output: Any = str) -> AgentRequest:
    return AgentRequest("Read the note.", ["context text"], output, tools, OpenAICompatRunner().spec("test-model"))


def start(tools: Any, *specs: ToolSpec, output: Any = str) -> Any:
    return asyncio.run(OpenAICompatRunner().start(request(*specs, output=output), tools))


def test_spec(server: Any) -> None:
    spec = OpenAICompatRunner().spec("test-model")
    assert spec.capabilities == RunnerCapabilities("best_effort", False, "native")
    assert spec.settings == {"base_url": f"{server.url}/v1", "temperature": 0, "seed": 0}


def test_a_call_without_a_model_is_refused(server: Any) -> None:
    spec = OpenAICompatRunner().spec(None)  # the CLI calls this to show the capabilities
    assert spec.capabilities.mid_step_resume == "native"
    with pytest.raises(ValueError, match="needs a model"):
        asyncio.run(OpenAICompatRunner().start(request()._replace(spec=spec), Tools()))
    assert server.requests == []


def test_tool_loop(server: Any) -> None:
    server.script = [reply(None, call("read_note"), finish="tool_calls"), reply("done")]
    tools = Tools()
    assert start(tools, READ) == AgentDone("done", "served-model", {"input_tokens": 20, "output_tokens": 10})
    assert server.requests[0]["tools"][0]["function"]["description"] == "Read a note."
    assert tools.calls == [ToolCall("call_1", "read_note", {"text": "hello"})]
    assert server.requests[1]["messages"][-1] == {"role": "tool", "tool_call_id": "call_1",
                                                  "content": '{"text": "stored"}'}


@pytest.mark.parametrize("text", ['{"output": {"severity": 3}}', '```json\n{"output": {"severity": 3}}\n```',
                                  '{"severity": 3}'])  # gpt-6-luna returns the value without the key
def test_typed_output(server: Any, text: str) -> None:
    server.script = [reply(text)]
    assert start(Tools(), output=Result).output == {"severity": 3}
    assert server.requests[0]["response_format"] == {"type": "json_object"}
    assert "severity" in server.requests[0]["messages"][0]["content"]


def test_a_typed_output_with_tools_asks_for_the_tools_first(server: Any) -> None:
    server.script = [reply(None, call("read_note"), finish="tool_calls"), reply('{"output": {"severity": 3}}')]
    assert start(Tools(), READ, output=Result).output == {"severity": 3}
    assert server.requests[0]["messages"][0]["content"].startswith("First call the functions")
    assert "response_format" not in server.requests[0]


def test_the_prompt_has_the_schema_of_the_whole_answer(server: Any) -> None:
    class Outer(BaseModel):
        inner: Result

    server.script = [reply('{"output": {"inner": {"severity": 3}}}')]
    start(Tools(), output=Outer)
    text = server.requests[0]["messages"][0]["content"]
    schema = json.loads(text[text.index("{"):])
    assert schema["required"] == ["output"] and schema["properties"]["output"]["type"] == "object"
    assert schema["properties"]["output"]["properties"]["inner"]["$ref"] == "#/$defs/Result" and "Result" in schema["$defs"]


def test_an_output_without_json_fails(server: Any) -> None:
    server.script = [reply("I cannot do this.")]
    with pytest.raises(ValueError, match='JSON object. Its answer starts with "I cannot do this.". For plain text, use output_type=str'):
        start(Tools(), output=Result)


def test_an_incomplete_reply_runs_no_tool(server: Any) -> None:
    server.script = [reply(None, call("read_note"), finish="length")]
    tools = Tools()
    with pytest.raises(RuntimeError, match="length"):
        start(tools, READ)
    assert tools.calls == []


def test_a_model_that_does_not_stop_is_stopped(server: Any) -> None:
    server.script = [reply(None, call("read_note")) for _ in range(MAX_TURNS + 1)]
    with pytest.raises(RuntimeError, match="did not finish"):
        start(Tools(), READ)
    assert len(server.requests) == MAX_TURNS


def test_an_error_status_does_not_show_the_key(server: Any) -> None:
    server.script = [(401, {"error": "bad key test-key"})]
    with pytest.raises(RuntimeError, match="status 401") as raised:
        start(Tools())
    assert "test-key" not in str(raised.value)


def test_a_redirect_is_not_followed(server: Any) -> None:
    server.script = [(307, {})]
    with pytest.raises(RuntimeError, match="status 307"):
        start(Tools())
    assert len(server.requests) == 1


@pytest.mark.parametrize("url", ["http://models.example.com/v1", "https://user:pass@example.com/v1", "file:///etc/hosts"])
def test_an_unsafe_url_is_refused(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setenv("OPENAI_COMPAT_BASE_URL", url)
    with pytest.raises(ValueError):
        OpenAICompatRunner()


def box_for(server: Any, project: Any) -> Any:
    return project("openai-compat", {"OPENAI_COMPAT_BASE_URL": f"{server.url}/v1"})


def test_cli_continues_the_conversation_after_an_approval(server: Any, project: Any) -> None:
    server.script = [reply(None, call("save_note"), finish="tool_calls"), reply('{"output": {"severity": 2}}')]
    box = box_for(server, project)
    box.suspend_and_approve()
    assert len(server.requests) == 1 and not (box.root / "note.txt").exists()
    assert '"SUCCEEDED"' in box.cli("resume", box.run_id, "--json")
    assert (box.root / "note.txt").read_text() == "hello"
    assert "HIT" in box.cli("replay", box.run_id)
    box.cli("rollback", box.run_id)
    assert not (box.root / "note.txt").exists()
    first, second = server.requests  # the first question goes to the model one time
    assert [message["role"] for message in second["messages"][len(first["messages"]):]] == ["assistant", "tool"]


def test_cli_reports_a_wrong_setting_without_a_traceback(project: Any) -> None:
    box = project("openai-compat", {"OPENAI_COMPAT_BASE_URL": "ftp://127.0.0.1/v1"})
    done = subprocess.run([sys.executable, "-m", "unop.cli", "run", "workflow.py"], cwd=box.root, env=box.env,
                          capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    assert done.returncode not in (0, 75)
    assert "runner openai-compat did not start" in done.stderr
    assert "Traceback" not in done.stderr


def test_resume_gives_the_results_and_the_new_directives(server: Any) -> None:
    write = READ._replace(name="save_note", risk="mutate")
    server.script = [reply(None, call("read_note"), call("save_note") | {"id": "call_2"}, finish="tool_calls"), reply("done")]
    runner, tools = OpenAICompatRunner(), Tools()
    asked = request(READ, write)
    waiting: Any = asyncio.run(runner.start(asked, tools))
    assert isinstance(waiting, AgentSuspended) and [item.id for item in waiting.pending] == ["call_2"] and tools.calls == []
    done: Any = asyncio.run(OpenAICompatRunner().resume(asked._replace(steers=["Use one word."]), waiting.continuation, {"call_2": True}, tools))
    assert done == AgentDone("done", "served-model", {"input_tokens": 20, "output_tokens": 10})
    assert [item.id for item in tools.calls] == ["call_1", "call_2"]
    sent = server.requests[1]["messages"]
    assert [message.get("tool_call_id") for message in sent[-3:]] == ["call_1", "call_2", None]
    assert sent[-1] == {"role": "user", "content": "Use one word."} and server.requests[1]["tools"] == server.requests[0]["tools"]
    denied: Any = asyncio.run(_deny(server, asked, waiting.continuation, tools))
    assert denied.output == "ok" and len(tools.calls) == 3
    assert "did not approve" in server.requests[2]["messages"][-1]["content"]


async def _deny(server: Any, asked: AgentRequest, continuation: bytes, tools: Tools) -> Any:
    server.script = [reply("ok")]
    return await OpenAICompatRunner().resume(asked, continuation, {"call_2": False}, tools)


def test_the_table_names_the_url_the_key_and_the_headers(server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTHER_KEY", "second-key")
    monkeypatch.setenv("OPENAI_COMPAT_BASE_URL", "http://127.0.0.1:9/v1")
    server.script = [reply("a"), reply("b"), (400, {"error": "second-key is wrong"})]
    asyncio.run(OpenAICompatRunner(base_url=f"{server.url}/v1").start(request(), Tools()))
    assert "Authorization" not in server.headers[0]  # the global key does not go to the URL of a table
    runner = OpenAICompatRunner(base_url=f"{server.url}/v1", api_key_env="OPENAI_COMPAT_API_KEY", headers={"X-Title": "unop", "api-key": "env://OTHER_KEY"})
    asyncio.run(runner.start(request(), Tools()))
    assert (server.headers[1]["Authorization"], server.headers[1]["X-Title"], server.headers[1]["api-key"]) == ("Bearer test-key", "unop", "second-key")
    assert "second-key" not in str(runner.spec("m"))
    with pytest.raises(RuntimeError) as error:
        asyncio.run(runner.start(request(), Tools()))
    assert "second-key" not in str(error.value)
    for options, words in (({"api_key_env": "ABSENT"}, "ABSENT is not set"), ({"headers": {"Host": "x"}}, "sets the header"),
                           ({"api_key_env": "OTHER_KEY", "headers": {"authorization": "x"}}, "sets the header"),
                           ({"base_url": "http://models.internal/v1", "headers": {"api-key": "env://OTHER_KEY"}}, "allow_insecure_http")):
        with pytest.raises(ValueError, match=words):
            OpenAICompatRunner(**options)


def test_a_busy_server_gets_the_request_again(server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr("unop_openai_compat.asyncio.sleep", sleep)
    server.script = [(429, {}, "7"), (503, {}), reply("done")]
    assert start(Tools()).output == "done" and waits == [7.0, 2.0]
    for script, count in (([(429, {})] * 3, 3), ([(429, {}, "3600")], 1), ([(500, {})], 1)):
        server.requests.clear()
        server.script = list(script)
        with pytest.raises(RuntimeError, match="sent status"):
            start(Tools())
        assert len(server.requests) == count
    assert _wait("Wed, 21 Oct 2015 07:28:00 GMT") == 0 and _wait("soon") is None and _wait(None) is None


def test_the_table_sets_the_limits(server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = OpenAICompatRunner(model="mine", max_turns=2, max_tokens=99, timeout_s=5)
    spec = runner.spec(None)
    assert spec.model == "mine" and spec.settings["max_tokens"] == 99 and runner.spec("other").model == "other"
    server.script = [reply(None, call("read_note")) for _ in range(3)]
    with pytest.raises(RuntimeError, match="2 turns"):
        asyncio.run(runner.start(request(READ)._replace(spec=spec), Tools()))
    assert len(server.requests) == 2 and server.requests[0]["max_tokens"] == 99
    with pytest.raises(ValueError, match="more than 0"):
        OpenAICompatRunner(max_turns=0)
    monkeypatch.setenv("OPENAI_COMPAT_BASE_URL", "http://models.internal/v1")
    with pytest.raises(ValueError, match="allow_insecure_http"):
        OpenAICompatRunner()
    OpenAICompatRunner(allow_insecure_http=True)


def test_the_plan_shows_the_names_of_the_secrets(project: Any) -> None:
    box = project("openai-compat", {"AZURE_KEY": "never-shown"})
    path = box.root / "workflow.py"
    path.write_text(path.read_text().replace("\n# ///\n", '\n# [tool.unop.plugins.openai-compat]\n'
                                             '# base_url = "https://a.example.com/v1"\n# headers = { api-key = "env://AZURE_KEY", X-Title = "a-hidden-title" }\n# ///\n', 1))
    text = box.cli("check", "workflow.py")
    assert "env://AZURE_KEY" in text and "https://a.example.com" in text and "never-shown" not in text and "a-hidden-title" not in text
