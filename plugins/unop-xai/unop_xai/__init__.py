"""AgentRunner for the xAI API with the official SDK, which uses gRPC."""

import base64
import json
import re
from collections.abc import Mapping, Sequence
from importlib.metadata import version
from typing import Any
from urllib.parse import unquote

from pydantic import create_model
from unop.contracts import AgentDone, AgentRequest, AgentSuspended, Invoke, RunnerCapabilities, RunnerSpec, ToolCall
from xai_sdk import AsyncClient  # type: ignore[import-untyped]
from xai_sdk.chat import chat_pb2, file, image, text, tool, tool_result, user  # type: ignore[import-untyped]

MODEL = "grok-4.7"
MAX_TOKENS = 16_000
MAX_TURNS = 20
TIMEOUT_S = 600.0
OWN = (chat_pb2.TOOL_CALL_TYPE_INVALID, chat_pb2.TOOL_CALL_TYPE_CLIENT_SIDE_TOOL)
ATTACHMENT = re.compile(r"data:([\w.+-]+/[\w.+-]+)((?:;[\w-]+=[^;,]*)*);base64,([A-Za-z0-9+/=\s]+)", re.A)
LINK = "data:text/uri-list,"  # then the address of an image, which the server of the model reads


class XaiRunner:
    """Run a manual tool loop. The SDK reads XAI_API_KEY. The adapter sends no tool that runs on the server of xAI,
    because the kernel cannot ask the user about such a call."""

    def __init__(self, *, model: str = MODEL, max_tokens: int = MAX_TOKENS, max_turns: int = MAX_TURNS, timeout_s: float = TIMEOUT_S, api_host: str = "api.x.ai") -> None:
        """The table [plugins.xai]. model: the default. api_host: a different region, such as us-east-1.api.x.ai."""
        if max_tokens < 1 or max_turns < 1 or timeout_s <= 0:
            raise ValueError("max_tokens, max_turns, and timeout_s must be more than 0")
        self._model, self._max_tokens, self._max_turns, self._timeout_s, self._host = model, max_tokens, max_turns, timeout_s, api_host

    def spec(self, model: str | None) -> RunnerSpec:
        return RunnerSpec("xai", version("xai-sdk"), model or self._model, {"max_tokens": self._max_tokens, "api_host": self._host},
                          RunnerCapabilities("strict", False, "native"))

    async def start(self, req: AgentRequest, invoke: Invoke) -> AgentDone | AgentSuspended:
        message = user(req.prompt, *(_content(item) for item in req.context))
        return await self._turns(req, {"messages": [_dump(message)], "turns": 0, "input_tokens": 0, "output_tokens": 0}, invoke)

    async def resume(self, req: AgentRequest, continuation: bytes, decisions: Mapping[str, bool], invoke: Invoke) -> AgentDone | AgentSuspended:
        state = json.loads(continuation)
        calls = _calls(_load(state["messages"][-1]).tool_calls)
        state["messages"] += _results(await _run(calls, req, decisions, invoke))
        state["messages"] += [_dump(user(item)) for item in req.steers[state.get("steers", 0):]]  # req has all directives since the start of the call
        state["steers"] = len(req.steers)
        return await self._turns(req, state, invoke)

    async def _turns(self, req: AgentRequest, state: dict[str, Any], invoke: Invoke) -> AgentDone | AgentSuspended:
        options: dict[str, Any] = {}
        if req.tools:
            options["tools"] = [tool(item.name, str(item.schema.get("description", "")), dict(item.schema)) for item in req.tools]
        if req.output_type is not str:  # the object gives a list or a number a permitted root
            schema = create_model("Output", output=(req.output_type, ...)).model_json_schema()
            options["response_format"] = chat_pb2.ResponseFormat(format_type=chat_pb2.FORMAT_TYPE_JSON_SCHEMA, schema=json.dumps(schema))
        async with AsyncClient(api_host=self._host, timeout=self._timeout_s) as client:
            while state["turns"] < self._max_turns:
                chat = client.chat.create(model=req.spec.model, messages=[_load(item) for item in state["messages"]], max_tokens=self._max_tokens, **options)
                reply = await chat.sample()
                state["turns"] += 1
                state["input_tokens"] += reply.usage.prompt_tokens
                state["output_tokens"] += max(reply.usage.completion_tokens, reply.usage.total_tokens - reply.usage.prompt_tokens)  # the total has the reasoning
                if reply.finish_reason not in ("REASON_STOP", "REASON_TOOL_CALLS"):  # the content can be incomplete: do not run its tool calls
                    raise RuntimeError(f"the model stopped without a usable output: {reply.finish_reason}")
                if any(call.type not in OWN for call in reply.tool_calls):
                    raise RuntimeError("the server used a tool that the workflow did not give")
                calls = _calls(reply.tool_calls)
                if not calls:
                    return AgentDone(reply.content if req.output_type is str else json.loads(reply.content)["output"], reply.proto.model or req.spec.model,
                                     {key: state[key] for key in ("input_tokens", "output_tokens")})
                chat.append(reply)  # with the encrypted reasoning
                state["messages"] = [_dump(message) for message in chat.messages]
                if pending := _pending(calls, req):
                    return AgentSuspended(json.dumps(state).encode(), pending)
                state["messages"] += _results(await _run(calls, req, {}, invoke))
        raise RuntimeError(f"the model did not finish in {self._max_turns} turns")


def _content(item: str) -> Any:
    """A context item that is one data: URL is an image or a file. Each other item is text."""
    if re.fullmatch(LINK + r"https?://\S+", item):
        return image(item.removeprefix(LINK))
    if not (found := ATTACHMENT.fullmatch(item)):
        return text(item)
    media, data = found[1].lower(), "".join(found[3].split())
    if media.startswith("image/"):
        return image(f"data:{media};base64,{data}")
    name = re.search(r";name=([^;,]+)", found[2])
    return file(data=base64.b64decode(data), filename=unquote(name[1]) if name else f"file.{media.partition('/')[2]}", mime_type=media)


def _dump(message: Any) -> str:
    return base64.b64encode(message.SerializeToString()).decode()


def _load(data: str) -> Any:
    return chat_pb2.Message.FromString(base64.b64decode(data))


def _calls(calls: Any) -> list[ToolCall]:
    return [ToolCall(call.id, call.function.name, json.loads(call.function.arguments or "{}")) for call in calls]


def _results(results: Sequence[tuple[ToolCall, bool, Any]]) -> list[str]:
    return [_dump(tool_result(json.dumps(value, ensure_ascii=False) if done else value, call.id)) for call, done, value in results]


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
