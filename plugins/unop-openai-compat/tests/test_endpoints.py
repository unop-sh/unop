"""connection:model-api, and the attachments of the runner."""

import asyncio
import base64
import json
import os
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from unop.contracts import AgentRequest, BlockedRequest, Request, Response
from unop.policy import Layer, decide
from unop_openai_compat import OpenAICompatRunner, _content
from unop_openai_compat.endpoints import ModelApiDriver

QUESTIONS = [{"type": "predicate", "name": "urgent", "instructions": "Is it urgent?"},
             {"type": "choice", "name": "team", "instructions": "Which team?", "choices": [{"value": "billing"}, {"value": "support"}]},
             {"type": "score", "name": "severity", "instructions": "How severe?", "levels": [{"label": "low"}, {"label": "high"}]}]
ANSWERS = [{"type": "predicate", "name": "urgent", "probability": 0.91},
           {"type": "choice", "name": "team", "choice": "billing", "confidence": 0.8, "probabilities": [{"value": "billing", "probability": 0.8}, {"value": "support", "probability": 0.2}]},
           {"type": "score", "name": "severity", "score": 0.7, "confidence": 0.7, "probabilities": [{"label": "low", "value": 0, "probability": 0.3}, {"label": "high", "value": 1, "probability": 0.7}]}]


class Raw:
    def __init__(self) -> None:
        self.script: list[tuple[int, str, bytes]] = []
        self.seen: list[tuple[str, dict[str, str], bytes]] = []
        raw = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None: ...

            def do_POST(self) -> None:
                raw.seen.append((self.path, {name.lower(): value for name, value in self.headers.items()}, self.rfile.read(int(self.headers["Content-Length"]))))
                status, kind, body = raw.script.pop(0)
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()


@pytest.fixture
def raw() -> Iterator[Raw]:
    server = Raw()
    yield server
    server.http.shutdown()
    server.http.server_close()


def made(path: str, base: str = "https://models.example.com", **args: Any) -> Request:
    return ModelApiDriver().canonicalize(Request("models", "POST", f"{base}/{path}", {"model": "m"} | args))


def ask(raw: Raw, path: str, answer: Any, kind: str = "application/json", status: int = 200, driver: ModelApiDriver | None = None, **args: Any) -> Response:
    raw.script.append((status, kind, answer if isinstance(answer, bytes) else json.dumps(answer).encode()))
    return asyncio.run((driver or ModelApiDriver(allow_private_network=True)).send(made(path, raw.url, **args), "test-key", "key", 10))


def test_decisions(raw: Raw) -> None:
    reply = ask(raw, "v1/decisions", {"model": "served", "answers": ANSWERS, "usage": {"input_tokens": 9}}, input="Charged two times", questions=QUESTIONS)
    assert reply.effect == "applied" and reply.body["answers"] == ANSWERS  # type: ignore[index, call-overload]
    path, headers, body = raw.seen[0]
    assert (path, headers["authorization"]) == ("/v1/decisions", "Bearer test-key") and json.loads(body)["questions"] == QUESTIONS
    refusal = [{"type": "refusal", "name": "urgent"}, *ANSWERS[1:]]
    assert ask(raw, "v1/decisions", {"answers": refusal}, input="x", questions=QUESTIONS).effect == "applied"


@pytest.mark.parametrize(("place", "change"), [
    (0, {"probability": 1.2}), (0, {"probability": float("nan")}), (0, {"probability": True}), (0, {"name": "other"}), (0, {"type": "score"}), (1, {"choice": "admin"}),
    (1, {"confidence": -1}), (1, {"probabilities": None}), (2, {"score": 1.5}), (2, {"score": -0.1})])
def test_a_wrong_decision_does_not_route_a_workflow(raw: Raw, place: int, change: dict[str, Any]) -> None:
    answers = [item | change if number == place else item for number, item in enumerate(ANSWERS)]
    reply = ask(raw, "v1/decisions", {"answers": answers}, input="x", questions=QUESTIONS)
    assert (reply.effect, reply.status) == ("unknown", None)
    assert ask(raw, "v1/decisions", {"answers": ANSWERS[:2]}, input="x", questions=QUESTIONS).effect == "unknown"


def test_embeddings(raw: Raw) -> None:
    rows = [{"index": 1, "embedding": [0.0, 1.0, 2.0]}, {"index": 0, "embedding": [1, 0, 0]}]
    body: Any = ask(raw, "openai/v1/embeddings", {"data": rows}, input=["a", "b"], dimensions=3).body
    assert [row["index"] for row in body["data"]] == [0, 1]
    assert ask(raw, "v1/embeddings", {"data": [{"index": 0, "embedding": [1.0]}]}, input="a").effect == "applied"
    assert ask(raw, "v1/embeddings", {"data": [{"index": 0, "embedding": [1.0]}]}, input=[1, 2, 3]).effect == "applied"  # tokens of one text
    for wrong in ([rows[0]], [rows[1], {"index": 1, "embedding": [1.0]}], [rows[1], {"index": 1, "embedding": [1, 2, float("nan")]}], [{"index": 0, "embedding": []}] * 2):
        assert ask(raw, "v1/embeddings", {"data": wrong}, input=["a", "b"]).effect == "unknown", wrong
    assert ask(raw, "v1/embeddings", {"data": rows}, input=["a", "b"], dimensions=4).effect == "unknown"


def test_rerank(raw: Raw) -> None:
    body: Any = ask(raw, "v1/rerank", {"results": [{"index": 0, "relevance_score": 0.1}, {"index": 1, "relevance_score": 0.9}]}, query="q", documents=["a", "b"]).body
    assert [row["index"] for row in body["results"]] == [1, 0]
    for wrong in ([{"index": 2, "relevance_score": 1}], [{"index": 0, "relevance_score": 1}] * 2, [{"index": -1, "relevance_score": 1}]):
        assert ask(raw, "v1/rerank", {"results": wrong}, query="q", documents=["a", "b"]).effect == "unknown"


def test_responses_and_images(raw: Raw) -> None:
    assert ask(raw, "v1/responses", {"output": []}, input=[{"role": "user", "content": [{"type": "input_text", "text": "a"}]}]).body == {"output": []}
    assert ask(raw, "v1/images/generations", {"data": [{"b64_json": "AA=="}]}, prompt="a cat").body == {"data": [{"b64_json": "AA=="}]}
    driver = ModelApiDriver()
    risks = [driver.classify(made("v1/responses", input="a", tools=tools)) for tools in ([], [{"type": "function", "name": "f"}], [{"type": "mcp"}], [{"type": "function"}, {"type": "code_interpreter"}], "x", ["x"])]
    assert risks == ["read", "read", "mutate", "mutate", "mutate", "mutate"]


def test_audio(raw: Raw) -> None:
    sound = b"RIFF\0\r\n--x\xff"
    file = {"base64": base64.b64encode(sound).decode(), "name": "call ü.wav", "content_type": "audio/wav"}
    more: dict[str, Any] = {"timestamp_granularities[]": ["word", "segment"]}
    assert ask(raw, "v1/audio/transcriptions", {"text": "hello"}, file=file, language="en", temperature=0, **more).body == {"text": "hello"}
    _, headers, body = raw.seen[0]
    mark = headers["content-type"].partition("boundary=")[2].encode()
    parts = body.split(b"--" + mark)
    assert parts[-1] == b"--\r\n" and len(parts) == 8 and parts[1].endswith(b"Content-Type: audio/wav\r\n\r\n" + sound + b"\r\n")
    assert b'name="model"\r\n\r\nm\r\n' in parts[2] and body.count(b'name="timestamp_granularities[]"') == 2
    assert ask(raw, "v1/audio/transcriptions", b"plain text\n", "text/plain", file=file, response_format="text").body == {"text": "plain text"}
    assert ask(raw, "v1/audio/speech", sound, "audio/mpeg", input="hello", voice="a").body == {"content_type": "audio/mpeg", "size": len(sound), "base64": base64.b64encode(sound).decode()}
    assert ask(raw, "v1/audio/speech", {"error": "x"}, input="hello", voice="a").effect == "unknown"


@pytest.mark.parametrize(("path", "args"), [
    ("v1/embeddings", {}), ("v1/embeddings", {"input": "a", "model": ""}), ("v1/files", {"input": "a"}), ("v1/embeddings/../decisions", {"input": "a", "questions": QUESTIONS}),
    ("v1/embeddings?x=1", {"input": "a"}), ("v1/myembeddings", {"input": "a"}), ("v1/responses", {"input": "a", "stream": True}), ("v1/responses", {"input": "a", "background": True}),
    ("v1/decisions", {"input": "a", "questions": []}), ("v1/decisions", {"input": "a", "questions": [{"type": "essay", "instructions": "a"}]}),
    ("v1/decisions", {"input": "a", "questions": [{"type": "choice", "instructions": "a", "choices": [{"value": "x"}]}]}),
    ("v1/audio/transcriptions", {"file": "a"}), ("v1/audio/transcriptions", {"file": {"base64": "AA==", "name": 'a"\r\nX: 1'}}), ("v1/audio/transcriptions", {"file": {"base64": "AA==", "name": "a"}, 'x"\r\n': 1})])
def test_a_wrong_request_is_refused(path: str, args: dict[str, Any]) -> None:
    with pytest.raises(BlockedRequest):
        made(path, **args)


def test_errors_and_limits(raw: Raw) -> None:
    assert [ask(raw, "v1/embeddings", {"error": "no"}, status=status, input="a").effect for status in (400, 401, 429, 500, 408)] == ["none", "none", "none", "unknown", "unknown"]
    small = ModelApiDriver(allow_private_network=True, max_bytes=60)
    assert ask(raw, "v1/embeddings", b" " * 61, driver=small, input="a").effect == "unknown"
    with pytest.raises(BlockedRequest, match="limit"):
        ask(raw, "v1/embeddings", b"", driver=small, input="a" * 60)
    with pytest.raises(BlockedRequest, match="non-public"):
        ask(raw, "v1/embeddings", b"", driver=ModelApiDriver(), input="a")


def test_a_different_header_for_the_key(raw: Raw) -> None:
    ask(raw, "v1/embeddings", {"data": [{"index": 0, "embedding": [1.0]}]}, driver=ModelApiDriver(allow_private_network=True, secret_header="api-key"), input="a")
    assert raw.seen[0][1]["api-key"] == "test-key" and "authorization" not in raw.seen[0][1]


def test_the_gate_and_the_paths() -> None:
    layers = [Layer("operator", {"connections": {"models": {"type": "model-api", "base_url": "https://models.example.com", "methods": ["POST"], "paths": ["v1/embeddings", "v1/responses"]}}})]
    driver = ModelApiDriver()
    gates = [decide(layers, request, driver.classify(request)).gate for request in (
        made("v1/embeddings", input="a"), made("v1/responses", input="a", tools=[{"type": "mcp"}]), made("v1/images/generations", prompt="a"), made("other/v1/embeddings", input="a"))]
    assert gates == ["allow", "ask", "deny", "deny"]


def test_attachments_of_the_runner(server: Any) -> None:
    data = base64.b64encode(b"\x89PNG").decode()
    cases = {f"data:image/png;base64,{data}": {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}},
             "data:text/uri-list,https://example.com/a.png": {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
             f"data:audio/mpeg;base64,{data}": {"type": "input_audio", "input_audio": {"data": data, "format": "mp3"}},
             f"data:video/mp4;base64,{data}": {"type": "video_url", "video_url": {"url": f"data:video/mp4;base64,{data}"}},
             f"data:application/pdf;name=my%20report.pdf;base64,{data}": {"type": "file", "file": {"filename": "my report.pdf", "file_data": f"data:application/pdf;base64,{data}"}}}
    assert [_content(text) for text in cases] == [[block] for block in cases.values()]
    for text in ("https://example.com/a.png", f"Look: data:image/png;base64,{data}", "data:image/png;base64,***", '{"type": "image_url"}', "data:text/uri-list,file:///etc/passwd"):
        assert _content(text) == text
    os.environ.pop("OPENAI_COMPAT_API_KEY", None)
    runner = OpenAICompatRunner(base_url=f"{server.url}/v1")
    server.script = [{"model": "m", "choices": [{"message": {"role": "assistant", "content": "a cat"}, "finish_reason": "stop"}]}]
    asyncio.run(runner.start(AgentRequest("What is it?", ["note", next(iter(cases))], str, (), runner.spec("m")), None))  # type: ignore[arg-type]
    assert [message["content"] for message in server.requests[0]["messages"]] == ["What is it?", "note", [next(iter(cases.values()))]]


def test_a_preset_gives_the_address_and_the_name_of_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from unop import plugins
    rows = {"a": {"base_url": "https://a.example.com", "paths": ["v1/embeddings", "openai/v1/chat/completions"], "secret_ref": "env://A_KEY"},
            "b": {"base_url": "http://127.0.0.1:1", "paths": ["chat/completions"]}, "c": {"base_url": "https://c.example.com", "paths": ["/x"]}}
    monkeypatch.setattr(plugins, "load", lambda name: lambda: {"connections": {"one": rows[name.removeprefix("pack:")]}})
    monkeypatch.setenv("A_KEY", "key-of-a")
    monkeypatch.setenv("OPENAI_COMPAT_API_KEY", "a different key")
    urls = [OpenAICompatRunner(preset=name).spec("m").settings["base_url"] for name in "ab"]
    assert urls == ["https://a.example.com/openai/v1", "http://127.0.0.1:1"]
    assert OpenAICompatRunner(preset="a")._headers == {"Authorization": "Bearer key-of-a"} and OpenAICompatRunner(preset="b")._headers == {}
    assert OpenAICompatRunner(preset="a", base_url="https://eu.example.com/v1").spec("m").settings["base_url"] == "https://eu.example.com/v1"
    with pytest.raises(ValueError, match="no path"):
        OpenAICompatRunner(preset="c")
    monkeypatch.delenv("A_KEY")
    with pytest.raises(ValueError, match="A_KEY is not set"):
        OpenAICompatRunner(preset="a")
