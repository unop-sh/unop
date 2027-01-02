"""AgentRunner for OpenAI-compatible /chat/completions endpoints. It uses the standard library only."""

import asyncio
import http.client
import ipaddress
import json
import os
import re
import time
from collections.abc import Mapping
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import unquote, urlsplit

from pydantic import TypeAdapter
from unop import plugins
from unop.contracts import (AgentDone, AgentRequest, AgentSuspended, Invoke, RunnerCapabilities, RunnerSpec,
                            ToolCall)
from unop.defaults.secrets import Redactor

VERSION = "6"  # change this when the request format changes: the journal pins it
MAX_TURNS = 20
MAX_BYTES = 16 * 1024 * 1024
TIMEOUT_S = 300
RETRIES = 2
MAX_WAIT_S = 60  # a longer Retry-After is an error
SAMPLING = {"temperature": 0, "seed": 0}  # a step that starts again must propose the same calls
ATTACHMENT = re.compile(r"data:([\w.+-]+/[\w.+-]+)((?:;[\w-]+=[^;,]*)*);base64,([A-Za-z0-9+/=\s]+)", re.A)
LINK = "data:text/uri-list,"  # then the address of an image, which the server of the model reads
FIXED = {"content-type", "content-length", "host", "transfer-encoding", "connection"}


class Busy(Exception):
    """Status 429 or 503: the server did not process the request."""

    def __init__(self, message: str, wait_s: float | None) -> None:
        super().__init__(message)
        self.wait_s = wait_s


class OpenAICompatRunner:
    """The endpoint of [plugins.openai-compat], or of OPENAI_COMPAT_BASE_URL and OPENAI_COMPAT_API_KEY, or a local Ollama."""

    def __init__(self, *, preset: str = "", base_url: str = "", api_key_env: str = "", headers: Mapping[str, str] = {}, model: str = "", max_turns: int = MAX_TURNS,
                 timeout_s: float = TIMEOUT_S, max_tokens: int | None = None, retries: int = RETRIES, allow_insecure_http: bool = False) -> None:
        """preset: a connection pack with a chat/completions path, such as those of unop-connectors. model: the default. max_tokens: None uses the default of the server. headers: a value env://NAME is a secret."""
        if max_turns < 1 or timeout_s <= 0 or retries < 0 or (max_tokens is not None and max_tokens < 1):
            raise ValueError("max_turns, timeout_s, and max_tokens must be more than 0, and retries must be 0 or more")
        if preset:
            address, name = _preset(preset)
            base_url, api_key_env = base_url or address, api_key_env or name
        self._model, self._max_turns, self._timeout_s, self._retries = model, max_turns, timeout_s, retries
        self._options: dict[str, Any] = SAMPLING | ({"max_tokens": max_tokens} if max_tokens else {})
        self._url = (base_url or os.environ.get("OPENAI_COMPAT_BASE_URL", "http://127.0.0.1:11434/v1")).rstrip("/")
        url = urlsplit(self._url)
        if url.scheme not in ("http", "https") or not url.hostname or url.username or url.query or url.fragment:
            raise ValueError("the base URL must be an http or https URL without credentials or a query")
        # A base_url of the table does not get the global key: the table must name each key that goes to its URL.
        key = _variable(api_key_env) if api_key_env else "" if base_url else os.environ.get("OPENAI_COMPAT_API_KEY", "")
        self._secrets = [key] if key else []
        self._headers = {"Authorization": f"Bearer {key}"} if key else {}
        for name, value in headers.items():
            if name.lower() in FIXED or (key and name.lower() == "authorization"):
                raise ValueError(f"the runner sets the header {name}")
            if value.startswith("env://"):
                value = _variable(value.removeprefix("env://"))
                self._secrets.append(value)
            self._headers[name] = value
        if self._secrets and url.scheme == "http" and not allow_insecure_http and not _loopback(url.hostname):
            raise ValueError("a key needs an https URL or a loopback address. For your own network, the operator can set"
                             " allow_insecure_http = true in [plugins.openai-compat] of policy.toml")

    def spec(self, model: str | None) -> RunnerSpec:
        # The kernel asks for the capabilities before it knows the model of a call. start() refuses an empty model.
        return RunnerSpec("openai-compat", VERSION, model or self._model, {"base_url": self._url, **self._options},
                          RunnerCapabilities("best_effort", False, "native"))

    async def start(self, req: AgentRequest, invoke: Invoke) -> AgentDone | AgentSuspended:
        if not req.spec.model:
            raise ValueError("runner openai-compat needs a model. Set the manifest key model, or ctx.agent.run(model=...)")
        messages: list[Any] = [{"role": "user", "content": req.prompt}, *({"role": "user", "content": _content(text)} for text in req.context)]
        if req.output_type is not str:
            value = TypeAdapter(req.output_type).json_schema()
            shared = {"$defs": value.pop("$defs")} if "$defs" in value else {}  # a $ref starts at the root
            schema = {"type": "object", "properties": {"output": value}, "required": ["output"]} | shared
            first = "First call the functions that you need. Answer only after you have their results. " if req.tools else ""
            messages.insert(0, {"role": "system", "content": f"{first}Return the final answer as one JSON object and no "
                                f"other text. The object must match this JSON schema: {json.dumps(schema)}"})
        return await self._turns(req, {"messages": messages, "input_tokens": 0, "output_tokens": 0}, invoke)

    async def resume(self, req: AgentRequest, continuation: bytes, decisions: Mapping[str, bool], invoke: Invoke) -> AgentDone | AgentSuspended:
        state = json.loads(continuation)
        await _run_tools(state["messages"], decisions, invoke, mutating={tool.name for tool in req.tools if tool.risk != "read"})
        new = req.steers[state.get("steers", 0):]  # req has all directives since the start of the call
        state["messages"] += [{"role": "user", "content": text} for text in new]
        state["steers"] = len(req.steers)
        return await self._turns(req, state, invoke)

    async def _turns(self, req: AgentRequest, state: dict[str, Any], invoke: Invoke) -> AgentDone | AgentSuspended:
        messages = state["messages"]
        body: dict[str, Any] = {"model": req.spec.model, "messages": messages} | self._options
        if req.tools:
            body["tools"] = [{"type": "function", "function": {
                "name": tool.name, "description": str(tool.schema.get("description", "")), "parameters": tool.schema}}
                             for tool in req.tools]
        elif req.output_type is not str:  # some servers do not call a tool in JSON mode
            body["response_format"] = {"type": "json_object"}
        mutating = {tool.name for tool in req.tools if tool.risk != "read"}
        while sum(message["role"] == "assistant" for message in messages) < self._max_turns:
            reply = await self._send(body)
            choice, message = reply["choices"][0], reply["choices"][0]["message"]
            counts = reply.get("usage") or {}
            state["input_tokens"] += counts.get("prompt_tokens") or 0
            state["output_tokens"] += counts.get("completion_tokens") or 0
            if choice.get("finish_reason") not in ("stop", "tool_calls", None):
                raise RuntimeError(f"the model stopped without a usable output: {choice['finish_reason']}")
            if not message.get("tool_calls"):
                text = message.get("content") or ""
                output = text if req.output_type is str else _parse(text)
                return AgentDone(output, reply.get("model") or req.spec.model, {key: state[key] for key in ("input_tokens", "output_tokens")})
            messages.append(message)
            if pending := [call for call in _calls(message) if call.tool in mutating]:
                return AgentSuspended(json.dumps(state).encode(), pending)
            await _run_tools(messages, {}, invoke, mutating=set())
        raise RuntimeError(f"the model did not finish in {self._max_turns} turns")

    async def _send(self, body: dict[str, Any]) -> dict[str, Any]:
        for number in range(self._retries + 1):
            try:
                return await asyncio.to_thread(self._post, body)
            except Busy as error:
                wait = 2.0 ** number if error.wait_s is None else error.wait_s
                if number == self._retries or wait > MAX_WAIT_S:
                    raise RuntimeError(str(error)) from None
                await asyncio.sleep(wait)
        raise AssertionError

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        url = urlsplit(self._url)
        connect = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        connection = connect(url.hostname or "", url.port, timeout=self._timeout_s)  # it does not follow a redirect
        headers = {"Content-Type": "application/json"} | self._headers
        try:
            connection.request("POST", f"{url.path}/chat/completions", json.dumps(body).encode(), headers)
            response = connection.getresponse()
            data = response.read(MAX_BYTES + 1)
        finally:
            connection.close()
        if len(data) > MAX_BYTES:
            raise RuntimeError(f"the endpoint sent more than {MAX_BYTES} bytes")
        text = Redactor(self._secrets).redact(data.decode(errors="replace"))  # the kernel does not know this key
        if response.status != 200:
            message = f"the endpoint sent status {response.status}: {text[:300]}"
            raise Busy(message, _wait(response.getheader("Retry-After"))) if response.status in (429, 503) else RuntimeError(message)
        reply: dict[str, Any] = json.loads(text)
        return reply


def _content(text: str) -> Any:
    """A context item that is one data: URL is an image, a sound, a video, or a file. Each other item is text."""
    if re.fullmatch(LINK + r"https?://\S+", text):
        return [{"type": "image_url", "image_url": {"url": text.removeprefix(LINK)}}]
    if not (found := ATTACHMENT.fullmatch(text)):
        return text
    media, data = found[1].lower(), "".join(found[3].split())
    url = f"data:{media};base64,{data}"
    kind, _, form = media.partition("/")
    if kind in ("image", "video"):
        return [{"type": f"{kind}_url", f"{kind}_url": {"url": url}}]
    if kind == "audio":
        return [{"type": "input_audio", "input_audio": {"data": data, "format": {"mpeg": "mp3", "x-wav": "wav", "wave": "wav", "vnd.wave": "wav"}.get(form, form)}}]
    name = re.search(r";name=([^;,]+)", found[2])
    return [{"type": "file", "file": {"filename": unquote(name[1]) if name else f"file.{form}", "file_data": url}}]


def _preset(name: str) -> tuple[str, str]:
    """The base URL, and the name of the variable with the key."""
    for row in plugins.load(f"pack:{name}")()["connections"].values():
        for path in row["paths"]:
            if f"/{path}".endswith("/chat/completions"):
                return f"{row['base_url']}/{path.removesuffix('chat/completions')}", row.get("secret_ref", "").removeprefix("env://")
    raise ValueError(f"the pack {name} has no path that ends with chat/completions")


def _variable(name: str) -> str:
    if not (value := os.environ.get(name, "")):
        raise ValueError(f"the environment variable {name} is not set")
    return value


def _wait(value: str | None) -> float | None:
    """Retry-After: a number of seconds, or a date."""
    try:
        return max(0.0, float(value)) if value and value.strip().isdigit() else max(0.0, parsedate_to_datetime(value or "").timestamp() - time.time())
    except ValueError:
        return None


def _calls(message: Mapping[str, Any]) -> list[ToolCall]:
    return [ToolCall(call["id"], call["function"]["name"], json.loads(call["function"]["arguments"] or "{}")) for call in message["tool_calls"]]


async def _run_tools(messages: list[Any], decisions: Mapping[str, bool], invoke: Invoke, *, mutating: set[str]) -> None:
    """Run the calls of the last message in order. Each call gets its own result message."""
    for call in _calls(messages[-1]):
        allowed = decisions.get(call.id, call.tool not in mutating)
        text = json.dumps(await invoke(call), ensure_ascii=False) if allowed else "The user did not approve this call."
        messages.append({"role": "tool", "tool_call_id": call.id, "content": text})


def _loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def _parse(text: str) -> Any:
    """Permit text or a code fence around the object, and an object without the key output. The kernel validates the value."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError(f"the model did not return a JSON object. Its answer starts with {json.dumps(text[:80], ensure_ascii=False)}. For plain text, use output_type=str")
    value: dict[str, Any] = json.loads(text[start:end + 1])
    return value.get("output", value)  # some models return the value itself
