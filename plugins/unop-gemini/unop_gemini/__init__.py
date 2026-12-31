"""AgentRunner for Google Gemini: the Gemini Developer API and Vertex AI."""

import base64
import json
import mimetypes
import os
import re
from collections.abc import Mapping, Sequence
from importlib.metadata import version
from typing import Any

from google import genai
from google.genai import types
from pydantic import create_model
from unop.contracts import (AgentDone, AgentRequest, AgentSuspended, Invoke, RunnerCapabilities, RunnerSpec,
                            ToolCall)

MODEL = "gemini-4-neon"
MAX_TOKENS = 16_000
MAX_TURNS = 20
TIMEOUT_S = 600.0
ATTACHMENT = re.compile(r"data:([\w.+-]+/[\w.+-]+)((?:;[\w-]+=[^;,]*)*);base64,([A-Za-z0-9+/=\s]+)", re.A)
LINK = "data:text/uri-list,"  # then the address of an image, which the server of the model reads


class GeminiRunner:
    """Run a manual tool loop. The SDK finds the credentials: GEMINI_API_KEY, or the default credentials of Google Cloud for Vertex AI.
    The automatic function calls of the SDK are off, because each call must go through the kernel."""

    def __init__(self, *, model: str = MODEL, max_tokens: int = MAX_TOKENS, max_turns: int = MAX_TURNS, timeout_s: float = TIMEOUT_S,
                 vertexai: bool = False, project: str = "", location: str = "") -> None:
        """The table [plugins.gemini]. model: the default. project and location: for Vertex AI, or GOOGLE_CLOUD_PROJECT and GOOGLE_CLOUD_LOCATION."""
        if max_tokens < 1 or max_turns < 1 or timeout_s <= 0:
            raise ValueError("max_tokens, max_turns, and timeout_s must be more than 0")
        if (project or location) and not vertexai:
            raise ValueError("project and location need vertexai = true")
        self._model, self._max_tokens, self._max_turns, self._timeout_s = model, max_tokens, max_turns, timeout_s
        self._cloud: dict[str, Any] = {"vertexai": vertexai} | {key: value for key, value in (("project", project), ("location", location)) if value}

    def spec(self, model: str | None) -> RunnerSpec:
        return RunnerSpec("gemini", version("google-genai"), model or self._model, {"max_tokens": self._max_tokens, **self._cloud},
                          RunnerCapabilities("strict", False, "native"))

    async def start(self, req: AgentRequest, invoke: Invoke) -> AgentDone | AgentSuspended:
        parts = [types.Part(text=req.prompt), *(_part(text) for text in req.context)]
        return await self._turns(req, {"contents": [_dump(types.Content(role="user", parts=parts))], "input_tokens": 0, "output_tokens": 0}, invoke)

    async def resume(self, req: AgentRequest, continuation: bytes, decisions: Mapping[str, bool], invoke: Invoke) -> AgentDone | AgentSuspended:
        state = json.loads(continuation)
        await _answer(state["contents"], req, decisions, invoke)
        new = req.steers[state.get("steers", 0):]  # req has all directives since the start of the call
        state["contents"][-1]["parts"] += [{"text": text} for text in new]
        state["steers"] = len(req.steers)
        return await self._turns(req, state, invoke)

    async def _turns(self, req: AgentRequest, state: dict[str, Any], invoke: Invoke) -> AgentDone | AgentSuspended:
        contents, options = state["contents"], dict[str, Any]()
        if req.tools:
            options["tools"] = [types.Tool(function_declarations=[types.FunctionDeclaration(
                name=tool.name, description=str(tool.schema.get("description", "")), parameters_json_schema=dict(tool.schema)) for tool in req.tools])]
        if req.output_type is not str:  # the object gives a list or a number a permitted root
            options |= {"response_mime_type": "application/json", "response_json_schema": create_model("Output", output=(req.output_type, ...)).model_json_schema()}
        config = types.GenerateContentConfig(max_output_tokens=self._max_tokens, automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True), **options)
        http = types.HttpOptions(timeout=int(self._timeout_s * 1000), base_url=None if self._cloud["vertexai"] else os.environ.get("GOOGLE_GEMINI_BASE_URL"))
        async with genai.Client(http_options=http, **self._cloud).aio as client:
            while sum(content["role"] == "model" for content in contents) < self._max_turns:
                reply = await client.models.generate_content(model=req.spec.model, contents=[_load(content) for content in contents], config=config)
                if usage := reply.usage_metadata:
                    state["input_tokens"] += (usage.prompt_token_count or 0) + (usage.tool_use_prompt_token_count or 0)
                    state["output_tokens"] += (usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0)
                found = reply.candidates[0] if reply.candidates else None
                if found is None or found.content is None or found.finish_reason != types.FinishReason.STOP:  # the content can be incomplete: do not run its tool calls
                    why = found.finish_reason if found else reply.prompt_feedback and reply.prompt_feedback.block_reason
                    raise RuntimeError(f"the model stopped without a usable output: {getattr(why, 'value', why) or 'no answer'}")
                contents.append(_dump(found.content) | {"role": "model"})
                calls = _calls(contents)
                if not calls:
                    text = "".join(part.text for part in found.content.parts or [] if part.text and not part.thought)
                    return AgentDone(text if req.output_type is str else json.loads(text)["output"], reply.model_version or req.spec.model,
                                     {key: state[key] for key in ("input_tokens", "output_tokens")})
                if pending := _pending(calls, req):
                    return AgentSuspended(json.dumps(state).encode(), pending)
                await _answer(contents, req, {}, invoke)
        raise RuntimeError(f"the model did not finish in {self._max_turns} turns")


def _part(text: str) -> types.Part:
    """A context item that is one data: URL is an image, a sound, a video, or a file. Each other item is text."""
    if re.fullmatch(LINK + r"https?://\S+", text):
        url = text.removeprefix(LINK)
        return types.Part(file_data=types.FileData(file_uri=url, mime_type=mimetypes.guess_type(url.partition("?")[0])[0] or "image/jpeg"))
    if found := ATTACHMENT.fullmatch(text):
        return types.Part(inline_data=types.Blob(mime_type=found[1].lower(), data=base64.b64decode(found[3])))
    return types.Part(text=text)


def _dump(content: types.Content) -> dict[str, Any]:
    """As JSON, with the thought signatures: the API needs them again."""
    data: dict[str, Any] = json.loads(content.model_dump_json(exclude_none=True))
    return {"parts": []} | data


def _load(content: Mapping[str, Any]) -> types.Content:
    return types.Content.model_validate_json(json.dumps(content))


def _calls(contents: Sequence[Mapping[str, Any]]) -> list[ToolCall]:
    """Older models give no ID. Then the position of the call is its ID."""
    return [ToolCall(call.get("id") or f"call-{len(contents)}-{number}", call.get("name", ""), call.get("args") or {})
            for number, part in enumerate(contents[-1]["parts"]) if (call := part.get("function_call"))]


async def _answer(contents: list[Any], req: AgentRequest, decisions: Mapping[str, bool], invoke: Invoke) -> None:
    """Run the calls of the last message in order. Put all results in one message."""
    given = {call["id"] for part in contents[-1]["parts"] if (call := part.get("function_call")) and call.get("id")}
    parts: list[Any] = []
    for call, done, value in await _run(_calls(contents), req, decisions, invoke):
        response = {"name": call.tool, "response": {"result" if done else "error": value}} | ({"id": call.id} if call.id in given else {})
        parts.append({"function_response": response})
    contents.append({"role": "user", "parts": parts})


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
