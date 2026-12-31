"""AgentRunner for the Cohere chat API with citations, and a connection for rerank and embed. Both use the official SDK."""

import json
import os
import re
from collections.abc import Mapping, Sequence
from importlib.metadata import version
from typing import Any
from urllib.parse import urlsplit

import httpx
from cohere import AsyncClientV2
from cohere.core import ApiError
from pydantic import BaseModel, create_model
from unop.contracts import (AgentDone, AgentRequest, AgentSuspended, BlockedRequest, Invoke, Request, Response, Risk, RunnerCapabilities, RunnerSpec,
                            ToolCall)
from unop.defaults.secrets import Redactor
from unop.policy import split

MODEL = "command-a-plus-05-2026"
MAX_TOKENS = 16_000
MAX_TURNS = 20
TIMEOUT_S = 600.0
FINAL = "final_answer"  # the API does not take a response format together with tools
ATTACHMENT = re.compile(r"data:([\w.+-]+/[\w.+-]+)((?:;[\w-]+=[^;,]*)*);base64,([A-Za-z0-9+/=\s]+)", re.A)
LINK = "data:text/uri-list,"  # then the address of an image, which the server of the model reads


class Citation(BaseModel):
    """text is characters start to end of the answer. sources: the numbers of the context items, from 1, or the ID of a tool call."""
    start: int
    end: int
    text: str
    sources: list[str]


class Cited(BaseModel):
    """As output_type: the answer, and which context item is the source of each part. The API makes the citations, not the text of the model."""
    text: str
    citations: list[Citation]


class CohereRunner:
    """Run a manual tool loop with the key in CO_API_KEY."""

    def __init__(self, *, model: str = MODEL, max_tokens: int = MAX_TOKENS, max_turns: int = MAX_TURNS, timeout_s: float = TIMEOUT_S,
                 base_url: str = "https://api.cohere.com") -> None:
        """The table [plugins.cohere]. model: the default. base_url: a private deployment."""
        if max_tokens < 1 or max_turns < 1 or timeout_s <= 0:
            raise ValueError("max_tokens, max_turns, and timeout_s must be more than 0")
        self._model, self._max_tokens, self._max_turns, self._timeout_s, self._url = model, max_tokens, max_turns, timeout_s, base_url

    def spec(self, model: str | None) -> RunnerSpec:
        return RunnerSpec("cohere", version("cohere"), model or self._model, {"max_tokens": self._max_tokens, "base_url": self._url},
                          RunnerCapabilities("strict", False, "native"))

    async def start(self, req: AgentRequest, invoke: Invoke) -> AgentDone | AgentSuspended:
        documents = list[Any]()
        content: list[Any] = [{"type": "text", "text": req.prompt}]
        for number, item in enumerate(req.context, 1):
            block = _block(item)
            if req.output_type is Cited and block["type"] == "text":
                documents.append({"id": str(number), "data": {"text": item}})
            else:
                content.append(block)
        return await self._turns(req, {"messages": [{"role": "user", "content": content}], "documents": documents, "input_tokens": 0, "output_tokens": 0}, invoke)

    async def resume(self, req: AgentRequest, continuation: bytes, decisions: Mapping[str, bool], invoke: Invoke) -> AgentDone | AgentSuspended:
        state = json.loads(continuation)
        state["messages"] += _results(await _run(_calls(state["messages"][-1]), req, decisions, invoke))
        state["messages"] += [{"role": "user", "content": text} for text in req.steers[state.get("steers", 0):]]  # req has all directives since the start of the call
        state["steers"] = len(req.steers)
        return await self._turns(req, state, invoke)

    async def _turns(self, req: AgentRequest, state: dict[str, Any], invoke: Invoke) -> AgentDone | AgentSuspended:
        messages, options = state["messages"], dict[str, Any]()
        typed = req.output_type not in (str, Cited)
        tools = [_tool(tool.name, str(tool.schema.get("description", "")), tool.schema) for tool in req.tools]
        if any(tool.name == FINAL for tool in req.tools):
            raise ValueError(f"the tool name {FINAL} belongs to the runner")
        if typed:  # the object gives a list or a number a permitted root
            schema = _strict(create_model("Output", output=(req.output_type, ...)).model_json_schema())
            if tools:
                tools.append(_tool(FINAL, "Give the final answer. Call it alone, after you have the results of the other tools.", schema))
                options["tool_choice"] = "REQUIRED"
            else:
                options["response_format"] = {"type": "json_object", "json_schema": schema}
        if tools:
            options |= {"tools": tools, "strict_tools": True}
        if state["documents"]:
            options["documents"] = state["documents"]
        async with _client(os.environ.get("CO_API_KEY", ""), self._url, self._timeout_s) as client:
            while sum(message["role"] == "assistant" for message in messages) < self._max_turns:
                reply = await client.chat(model=req.spec.model, messages=messages, max_tokens=self._max_tokens, **options)
                if reply.usage and reply.usage.tokens:
                    state["input_tokens"] += int(reply.usage.tokens.input_tokens or 0)
                    state["output_tokens"] += int(reply.usage.tokens.output_tokens or 0)
                if reply.finish_reason not in ("COMPLETE", "TOOL_CALL"):  # the content can be incomplete: do not run its tool calls
                    raise RuntimeError(f"the model stopped without a usable output: {reply.finish_reason}")
                message = json.loads(reply.message.model_dump_json(exclude_none=True)) | {"role": "assistant"}
                calls = _calls(message)
                usage = {key: state[key] for key in ("input_tokens", "output_tokens")}
                if typed and tools and [call.tool for call in calls] == [FINAL]:
                    return AgentDone(calls[0].args["output"], req.spec.model, usage)
                if not calls:
                    text = "".join(block["text"] for block in message.get("content") or [] if block["type"] == "text")
                    if typed and tools:
                        raise RuntimeError(f"the model answered without {FINAL}")
                    return AgentDone(_cited(text, message) if req.output_type is Cited else json.loads(text)["output"] if typed else text, req.spec.model, usage)
                messages.append(message)
                if pending := _pending(calls, req):
                    return AgentSuspended(json.dumps(state).encode(), pending)
                messages += _results(await _run(calls, req, {}, invoke))
        raise RuntimeError(f"the model did not finish in {self._max_turns} turns")


class CohereDriver:
    """RERANK and EMBED. The path is the model, thus paths lists the permitted models. Both change nothing."""
    idempotent = False
    operations = ("RERANK", "EMBED")

    def canonicalize(self, raw: Request) -> Request:
        where, op, args = f"{raw.connection}:", raw.op.upper(), dict(raw.args)
        base, model = split(raw.target)
        url = urlsplit(base)
        if url.scheme != "https" and not (url.scheme == "http" and url.hostname in ("127.0.0.1", "localhost", "::1")):
            raise BlockedRequest(f"{where} base_url must be an https URL")
        if op not in self.operations or not re.fullmatch(r"[\w.-]+", model, re.A):
            raise BlockedRequest(f"{where} use RERANK or EMBED, and a path that is the name of a model")
        needed, extra = ({"query", "documents"}, {"top_n", "max_tokens_per_doc"}) if op == "RERANK" else ({"texts", "input_type"}, {"output_dimension"})
        if missing := needed - args.keys():
            raise BlockedRequest(f"{where} {op} needs {', '.join(sorted(missing))}")
        if unknown := args.keys() - needed - extra:
            raise BlockedRequest(f"{where} {op} does not take {', '.join(sorted(unknown))}")
        texts = args["documents" if op == "RERANK" else "texts"]
        if not isinstance(texts, list) or not texts or not all(isinstance(text, str) and text for text in texts):
            raise BlockedRequest(f"{where} give a list of texts that are not empty")
        return raw._replace(op=op, args=args)

    def classify(self, req: Request) -> Risk:
        return "read"

    async def send(self, req: Request, secret: str | None, external_key: str, timeout_s: float) -> Response:
        clean = Redactor([secret or ""]).redact
        base, model = split(req.target)
        args: Any = dict(req.args)
        try:
            async with _client(secret or "", base, timeout_s) as client:
                if req.op == "RERANK":
                    ranked = await client.rerank(model=model, **args)
                    rows: list[Any] = [{"index": row.index, "score": row.relevance_score, "text": args["documents"][row.index]} for row in ranked.results]
                    return Response(ranked.id or "", "applied", 200, {"model": model, "results": rows})
                made = await client.embed(model=model, embedding_types=["float"], **args)
                vectors = made.embeddings.float_ or []
        except ApiError as error:
            return Response("", "none", error.status_code, clean(str(error.body))[:2000])
        except (httpx.HTTPError, IndexError, ValueError) as error:
            return Response("", "none", None, clean(f"{type(error).__name__}: {error}")[:2000])
        if len(vectors) != len(args["texts"]) or len({len(vector) for vector in vectors}) != 1:
            return Response("", "none", None, "the server did not send one vector for each text")
        return Response(made.id or "", "applied", 200, {"model": model, "vectors": vectors})


def _client(key: str, base_url: str, timeout_s: float) -> AsyncClientV2:
    if not key:
        raise ValueError("Cohere needs a key: set CO_API_KEY for the runner, or secret_ref for the connection")
    http = httpx.AsyncClient(timeout=timeout_s, follow_redirects=False)  # a redirect must not get the key or the documents
    return AsyncClientV2(key, base_url=base_url, timeout=timeout_s, max_retries=0, httpx_client=http, log_warning_experimental_features=False)


def _tool(name: str, description: str, schema: Mapping[str, Any]) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": _strict(dict(schema))}}


def _block(text: str) -> dict[str, Any]:
    """A context item that is one data: URL is an image. Each other item is text."""
    if re.fullmatch(LINK + r"https?://\S+", text):
        return {"type": "image_url", "image_url": {"url": text.removeprefix(LINK)}}
    if not (found := ATTACHMENT.fullmatch(text)):
        return {"type": "text", "text": text}
    if not found[1].lower().startswith("image/"):
        raise ValueError(f"Cohere takes images and text, not {found[1]}")
    return {"type": "image_url", "image_url": {"url": f"data:{found[1].lower()};base64,{''.join(found[3].split())}"}}


def _cited(text: str, message: Mapping[str, Any]) -> dict[str, Any]:
    return {"text": text, "citations": [{"start": item.get("start", 0), "end": item.get("end", 0), "text": item.get("text", ""),
                                         "sources": [source.get("id", "") for source in item.get("sources") or []]} for item in message.get("citations") or []]}


def _calls(message: Mapping[str, Any]) -> list[ToolCall]:
    return [ToolCall(call["id"], call["function"]["name"], json.loads(call["function"].get("arguments") or "{}")) for call in message.get("tool_calls") or []]


def _results(results: Sequence[tuple[ToolCall, bool, Any]]) -> list[dict[str, Any]]:
    return [{"role": "tool", "tool_call_id": call.id, "content": [{"type": "document", "document": {
        "id": call.id, "data": {"result" if done else "error": json.dumps(value, ensure_ascii=False) if done else value}}}]} for call, done, value in results]


def _strict(node: Any) -> Any:
    """Each object gets only its named fields. An object with free keys has no strict form."""
    if isinstance(node, list):
        return [_strict(item) for item in node]
    if not isinstance(node, dict):
        return node
    if node.get("type") == "object":
        if node.get("additionalProperties") or ("properties" not in node and node.get("additionalProperties") is not False):
            raise ValueError(f"strict schemas do not permit free keys in {node.get('title', 'an object')}. "
                             "Use a model with named fields, or a list of key and value items")
        node = node | {"additionalProperties": False}
    return {key: _strict(value) for key, value in node.items()}


async def _run(calls: Sequence[ToolCall], req: AgentRequest, decisions: Mapping[str, bool], invoke: Invoke) -> list[tuple[ToolCall, bool, Any]]:
    """Run the calls in order. A tool that can change something runs only after an explicit yes for this call."""
    tools, results = {tool.name: tool for tool in req.tools}, list[tuple[ToolCall, bool, Any]]()
    for call in calls:
        if call.tool == FINAL:
            results.append((call, False, "Call this alone, after you have the results of the other tools."))
        elif call.tool not in tools:
            results.append((call, False, "There is no tool with this name."))
        elif tools[call.tool].risk != "read" and decisions.get(call.id) is not True:
            results.append((call, False, "The user did not approve this call."))
        else:
            results.append((call, True, await invoke(call)))
    return results


def _pending(calls: Sequence[ToolCall], req: AgentRequest) -> list[ToolCall]:
    if len({call.id for call in calls}) != len(calls):  # one answer of the user must not permit two calls
        raise RuntimeError("the model gave two tool calls the same ID")
    guarded = {tool.name for tool in req.tools if tool.risk != "read"}
    return [call for call in calls if call.tool in guarded]
