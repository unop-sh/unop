"""AgentRunner for the Mistral AI chat API with the official SDK."""

import json
import os
import re
from collections.abc import Mapping, Sequence
from importlib.metadata import version
from typing import Any
from urllib.parse import unquote

from mistralai.client import Mistral
from pydantic import create_model
from unop.contracts import AgentDone, AgentRequest, AgentSuspended, Invoke, RunnerCapabilities, RunnerSpec, ToolCall

MODEL = "mistral-large-latest"
MAX_TOKENS = 16_000
MAX_TURNS = 20
TIMEOUT_S = 600.0
ATTACHMENT = re.compile(r"data:([\w.+-]+/[\w.+-]+)((?:;[\w-]+=[^;,]*)*);base64,([A-Za-z0-9+/=\s]+)", re.A)
LINK = "data:text/uri-list,"  # then the address of an image, which the server of the model reads


class MistralRunner:
    """Run a manual tool loop with the key in MISTRAL_API_KEY."""

    def __init__(self, *, model: str = MODEL, max_tokens: int = MAX_TOKENS, max_turns: int = MAX_TURNS, timeout_s: float = TIMEOUT_S,
                 server_url: str = "https://api.mistral.ai") -> None:
        """The table [plugins.mistral]. model: the default. server_url: a different server that has the API of Mistral."""
        if max_tokens < 1 or max_turns < 1 or timeout_s <= 0:
            raise ValueError("max_tokens, max_turns, and timeout_s must be more than 0")
        self._model, self._max_tokens, self._max_turns, self._timeout_s, self._url = model, max_tokens, max_turns, timeout_s, server_url

    def spec(self, model: str | None) -> RunnerSpec:
        return RunnerSpec("mistral", version("mistralai"), model or self._model, {"max_tokens": self._max_tokens, "server_url": self._url},
                          RunnerCapabilities("strict", False, "native"))

    async def start(self, req: AgentRequest, invoke: Invoke) -> AgentDone | AgentSuspended:
        content = [{"type": "text", "text": req.prompt}, *(_chunk(text) for text in req.context)]
        return await self._turns(req, {"messages": [{"role": "user", "content": content}], "input_tokens": 0, "output_tokens": 0}, invoke)

    async def resume(self, req: AgentRequest, continuation: bytes, decisions: Mapping[str, bool], invoke: Invoke) -> AgentDone | AgentSuspended:
        state = json.loads(continuation)
        state["messages"] += _results(await _run(_calls(state["messages"][-1]), req, decisions, invoke))
        state["messages"] += [{"role": "user", "content": text} for text in req.steers[state.get("steers", 0):]]  # req has all directives since the start of the call
        state["steers"] = len(req.steers)
        return await self._turns(req, state, invoke)

    async def _turns(self, req: AgentRequest, state: dict[str, Any], invoke: Invoke) -> AgentDone | AgentSuspended:
        messages, options = state["messages"], dict[str, Any]()
        if req.tools:
            options["tools"] = [{"type": "function", "function": {"name": tool.name, "description": str(tool.schema.get("description", "")),
                                                                  "parameters": _strict(dict(tool.schema)), "strict": True}} for tool in req.tools]
        if req.output_type is not str:  # the object gives a list or a number a permitted root
            schema = _strict(create_model("Output", output=(req.output_type, ...)).model_json_schema())
            options["response_format"] = {"type": "json_schema", "json_schema": {"name": "output", "schema": schema, "strict": True}}
        if not (key := os.environ.get("MISTRAL_API_KEY")):
            raise RuntimeError("the environment variable MISTRAL_API_KEY is not set")
        async with Mistral(api_key=key, server_url=self._url, timeout_ms=int(self._timeout_s * 1000)) as client:
            while sum(message["role"] == "assistant" for message in messages) < self._max_turns:
                reply = await client.chat.complete_async(model=req.spec.model, messages=messages, max_tokens=self._max_tokens, **options)
                state["input_tokens"] += reply.usage.prompt_tokens or 0
                state["output_tokens"] += reply.usage.completion_tokens or 0
                choice = reply.choices[0]
                if choice.message is None or choice.finish_reason not in ("stop", "tool_calls"):  # the content can be incomplete: do not run its tool calls
                    raise RuntimeError(f"the model stopped without a usable output: {choice.finish_reason}")
                message = choice.message.model_dump(mode="json", by_alias=True, exclude_none=True) | {"role": "assistant"}
                calls = _calls(message)
                if not calls:
                    text = _text(message.get("content") or "")
                    return AgentDone(text if req.output_type is str else json.loads(text)["output"], reply.model or req.spec.model,
                                     {key: state[key] for key in ("input_tokens", "output_tokens")})
                messages.append(message)
                if pending := _pending(calls, req):
                    return AgentSuspended(json.dumps(state).encode(), pending)
                messages += _results(await _run(calls, req, {}, invoke))
        raise RuntimeError(f"the model did not finish in {self._max_turns} turns")


def _chunk(text: str) -> dict[str, Any]:
    """A context item that is one data: URL is an image, a sound, or a document. Each other item is text."""
    if re.fullmatch(LINK + r"https?://\S+", text):
        return {"type": "image_url", "image_url": text.removeprefix(LINK)}
    if not (found := ATTACHMENT.fullmatch(text)):
        return {"type": "text", "text": text}
    media, data = found[1].lower(), "".join(found[3].split())
    if media.startswith("image/"):
        return {"type": "image_url", "image_url": f"data:{media};base64,{data}"}
    if media.startswith("audio/"):
        return {"type": "input_audio", "input_audio": data}
    name = re.search(r";name=([^;,]+)", found[2])
    return {"type": "document_url", "document_url": f"data:{media};base64,{data}", "document_name": unquote(name[1]) if name else f"file.{media.partition('/')[2]}"}


def _text(content: Any) -> str:
    """A reasoning model sends a list: its thoughts, then the text."""
    return content if isinstance(content, str) else "".join(chunk["text"] for chunk in content if chunk.get("type") == "text")


def _calls(message: Mapping[str, Any]) -> list[ToolCall]:
    calls = []
    for call in message.get("tool_calls") or []:
        arguments = call["function"]["arguments"]
        calls.append(ToolCall(call.get("id") or "", call["function"]["name"], json.loads(arguments or "{}") if isinstance(arguments, str) else arguments))
    return calls


def _results(results: Sequence[tuple[ToolCall, bool, Any]]) -> list[dict[str, Any]]:
    return [{"role": "tool", "tool_call_id": call.id, "name": call.tool, "content": json.dumps(value, ensure_ascii=False) if done else value} for call, done, value in results]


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
        if call.tool not in tools:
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
