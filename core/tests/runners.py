"""Test AgentRunner. It suspends before a mutating tool, as a native adapter does."""

import json
import os
from collections.abc import Mapping
from pathlib import Path

from unop.contracts import (AgentDone, AgentRequest, AgentSuspended, Invoke, Json, RunnerCapabilities, RunnerSpec,
                            ToolCall)


class SuspendingRunner:
    """Environment: UNOP_TEST_PROMPTS = record file. UNOP_TEST_ARG = item name to use on resume."""

    def spec(self, model: str | None) -> RunnerSpec:
        return RunnerSpec("test", "1", model or "test-model", {}, RunnerCapabilities("strict", True, "native"))

    async def start(self, req: AgentRequest, invoke: Invoke) -> AgentDone | AgentSuspended:
        if path := os.environ.get("UNOP_TEST_PROMPTS"):
            Path(path).write_text(repr(req))
        if not req.tools:
            return AgentDone("done", "test-model", {})
        return AgentSuspended(json.dumps({"name": "a"}).encode(), [ToolCall("call-1", "create_item", {"name": "a"})])

    async def resume(self, req: AgentRequest, continuation: bytes, decisions: Mapping[str, bool],
                     invoke: Invoke) -> AgentDone | AgentSuspended:
        name: Json = os.environ.get("UNOP_TEST_ARG") or json.loads(continuation)["name"]
        if decisions["call-1"]:
            await invoke(ToolCall("call-1", "create_item", {"name": name}))
        return AgentDone("done", "test-model", {})


class ProgramRunner(SuspendingRunner):
    """A generated program that calls a mutating tool."""

    async def start(self, req: AgentRequest, invoke: Invoke) -> AgentDone | AgentSuspended:
        try:
            await invoke(ToolCall("call-1", "create_item", {"name": "a"}, caller="program"))
        except Exception:
            return AgentDone("refused", "test-model", {})
        return AgentDone("invoked", "test-model", {})


class SteeredRunner(SuspendingRunner):
    """Write one line for each start and resume."""

    def _log(self, at: str, req: AgentRequest) -> None:
        with open(os.environ["UNOP_TEST_PROMPTS"], "a") as file:
            file.write(json.dumps({"at": at, "prompt": req.prompt, "context": list(req.context), "steers": list(req.steers)}) + "\n")

    async def start(self, req: AgentRequest, invoke: Invoke) -> AgentDone | AgentSuspended:
        self._log("start", req)
        if not req.tools:
            return AgentDone("done", "test-model", {})
        return AgentSuspended(json.dumps({"name": "a"}).encode(), [ToolCall("call-1", "create_item", {"name": "a"})])

    async def resume(self, req: AgentRequest, continuation: bytes, decisions: Mapping[str, bool],
                     invoke: Invoke) -> AgentDone | AgentSuspended:
        self._log("resume", req)
        return await super().resume(req, continuation, decisions, invoke)
