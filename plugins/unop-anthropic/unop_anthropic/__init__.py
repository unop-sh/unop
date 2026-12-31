"""AgentRunner for the Anthropic Messages API."""

import json
from collections.abc import Mapping, Sequence
from importlib.metadata import version
from typing import Any

from anthropic import AsyncAnthropic, transform_schema
from pydantic import create_model
from unop.contracts import (AgentDone, AgentRequest, AgentSuspended, Invoke, Json, RunnerCapabilities, RunnerSpec,
                            ToolCall)

MODEL = "claude-opus-5-6"
MAX_TOKENS = 16_000
MAX_TURNS = 20
TIMEOUT_S = 600.0  # shortcut: no streaming, use messages.stream if a reply needs more time than an idle connection has


class AnthropicRunner:
    """Run a manual tool loop. The SDK finds the credentials. The adapter does not enable a fallback model,
    because the journal pins the model. A refusal fails the step."""

    def __init__(self, *, model: str = MODEL, max_tokens: int = MAX_TOKENS, max_turns: int = MAX_TURNS, timeout_s: float = TIMEOUT_S) -> None:
        """The table [plugins.anthropic]. model: the default."""
        if max_tokens < 1 or max_turns < 1 or timeout_s <= 0:
            raise ValueError("max_tokens, max_turns, and timeout_s must be more than 0")
        self._model, self._max_tokens, self._max_turns, self._timeout_s = model, max_tokens, max_turns, timeout_s

    def spec(self, model: str | None) -> RunnerSpec:
        return RunnerSpec("anthropic", version("anthropic"), model or self._model, {"max_tokens": self._max_tokens},
                          RunnerCapabilities("strict", False, "native"))

    async def start(self, req: AgentRequest, invoke: Invoke) -> AgentDone | AgentSuspended:
        content = [{"type": "text", "text": text} for text in (req.prompt, *req.context)]
        state = {"messages": [{"role": "user", "content": content}], "input_tokens": 0, "output_tokens": 0}
        return await self._turns(req, state, invoke)

    async def resume(self, req: AgentRequest, continuation: bytes, decisions: Mapping[str, bool],
                     invoke: Invoke) -> AgentDone | AgentSuspended:
        state = json.loads(continuation)
        mutating = {tool.name for tool in req.tools if tool.risk != "read"}
        await _run_tools(state["messages"], decisions, invoke, mutating=mutating)
        new = req.steers[state.get("steers", 0):]  # req has all directives since the start of the call
        state["messages"][-1]["content"] += [{"type": "text", "text": text} for text in new]
        state["steers"] = len(req.steers)
        return await self._turns(req, state, invoke)

    async def _turns(self, req: AgentRequest, state: dict[str, Any], invoke: Invoke) -> AgentDone | AgentSuspended:
        messages = state["messages"]
        options: dict[str, Any] = {}
        if req.tools:
            options["tools"] = [{"name": tool.name, "description": str(tool.schema.get("description", "")), "strict": True, "input_schema": _schema(tool.schema)}
                                for tool in req.tools]
        if req.output_type is not str:  # the object gives a list or a number a permitted root
            wrapper = create_model("Output", output=(req.output_type, ...))
            options["output_config"] = {"format": {"type": "json_schema", "schema": _schema(wrapper.model_json_schema())}}
        mutating = {tool.name for tool in req.tools if tool.risk != "read"}
        while sum(message["role"] == "assistant" for message in messages) < self._max_turns:
            async with AsyncAnthropic(timeout=self._timeout_s) as client:
                reply = await client.messages.create(model=req.spec.model, max_tokens=self._max_tokens, messages=messages, **options)
            state["input_tokens"] += reply.usage.input_tokens
            state["output_tokens"] += reply.usage.output_tokens
            if reply.stop_reason == "end_turn":
                texts = [block.text for block in reply.content if block.type == "text"]
                output = "".join(texts) if req.output_type is str else json.loads(texts[-1])["output"]
                return AgentDone(output, reply.model, {key: state[key] for key in ("input_tokens", "output_tokens")})
            if reply.stop_reason != "tool_use":  # the content can be incomplete: do not run its tool calls
                raise RuntimeError(f"the model stopped without a usable output: {reply.stop_reason}")
            messages.append({"role": "assistant", "content": [block.to_dict(mode="json") for block in reply.content]})
            pending = [call for call in _calls(messages) if call.tool in mutating]
            if pending:
                return AgentSuspended(json.dumps(state).encode(), pending)
            await _run_tools(messages, {}, invoke)
        raise RuntimeError(f"the model did not finish in {self._max_turns} turns")


def _calls(messages: Sequence[Mapping[str, Any]]) -> list[ToolCall]:
    return [ToolCall(block["id"], block["name"], block["input"])
            for block in messages[-1]["content"] if block["type"] == "tool_use"]


async def _run_tools(messages: list[Any], decisions: Mapping[str, bool], invoke: Invoke, *,
                     mutating: set[str] | None = None) -> None:
    """Run the calls of the last message in order. Put all results in one message."""
    results: list[Json] = []
    guarded = mutating or set()
    for call in _calls(messages):
        allowed = decisions.get(call.id, call.tool not in guarded)
        text = json.dumps(await invoke(call), ensure_ascii=False) if allowed else "The user did not approve this call."
        results.append({"type": "tool_result", "tool_use_id": call.id, "content": text, "is_error": not allowed})
    messages.append({"role": "user", "content": results})


def _schema(schema: Mapping[str, Any]) -> dict[str, Any]:
    _reject_open_objects(schema)
    return transform_schema(json.loads(json.dumps(schema)))


def _reject_open_objects(node: Any) -> None:
    """The SDK changes an object with free keys to an empty object, and the API then returns {}."""
    if isinstance(node, dict):
        if node.get("additionalProperties") or (node.get("type") == "object" and "properties" not in node
                                                and node.get("additionalProperties") is not False):
            raise ValueError(f"strict schemas do not permit free keys in {node.get('title', 'an object')}. "
                             "Use a model with named fields, or a list of key and value items")
        node = list(node.values())
    if isinstance(node, list):
        for item in node:
            _reject_open_objects(item)
