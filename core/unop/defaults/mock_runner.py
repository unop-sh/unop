"""Deterministic AgentRunner for dry runs and tests."""

import json
from collections.abc import Mapping, Sequence

from ..contracts import (AgentDone, AgentRequest, AgentSuspended, Invoke, Json, RunnerCapabilities, RunnerSpec,
                         ToolCall)


class MockAgentRunner:
    """Invoke each scripted tool call in order. Suspend before a mutating tool. Then return output."""

    def __init__(self, *, calls: Sequence[ToolCall] = (), output: Json = None) -> None:
        self._calls = calls
        self._output = output

    def spec(self, model: str | None) -> RunnerSpec:
        return RunnerSpec("mock", "1", model or "mock", {}, RunnerCapabilities("strict", True, "native"))

    async def start(self, req: AgentRequest, invoke: Invoke) -> AgentDone | AgentSuspended:
        return await self._continue(req, 0, {}, invoke)

    async def resume(self, req: AgentRequest, continuation: bytes, decisions: Mapping[str, bool],
                     invoke: Invoke) -> AgentDone | AgentSuspended:
        return await self._continue(req, json.loads(continuation), decisions, invoke)

    async def _continue(self, req: AgentRequest, index: int, decisions: Mapping[str, bool],
                        invoke: Invoke) -> AgentDone | AgentSuspended:
        mutating = {tool.name for tool in req.tools if tool.risk == "mutate"}
        for position, call in enumerate(self._calls[index:], index):
            if call.tool in mutating and call.caller == "direct" and call.id not in decisions:
                return AgentSuspended(json.dumps(position).encode(), [call])
            if decisions.get(call.id, True):
                await invoke(call)
        return AgentDone(self._output, "mock", {})
