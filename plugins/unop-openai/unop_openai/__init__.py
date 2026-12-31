"""AgentRunner for the OpenAI Agents SDK."""

import json
from collections.abc import Mapping, Sequence
from importlib.metadata import version
from typing import Any

from agents import Agent, FunctionTool, RunConfig, Runner, RunState, ToolExecutionConfig
from agents.models.default_models import get_default_model
from agents.run import CallModelData, ModelInputData
from agents.tool import ProgrammaticToolCallingTool, Tool
from agents.tool_context import ToolContext
from unop.contracts import (AgentDone, AgentRequest, AgentSuspended, Invoke, RunnerCapabilities, RunnerSpec,
                            ToolCall, ToolSpec)


class OpenAIRunner:
    """Run one agent. The SDK reads OPENAI_API_KEY. The adapter gives no application context to the SDK."""

    def __init__(self, *, code_mode: bool = False) -> None:
        """Set code_mode only for a model that supports programmatic tool calling."""
        self._code_mode = code_mode

    def spec(self, model: str | None) -> RunnerSpec:
        return RunnerSpec("openai", version("openai-agents"), model or get_default_model(),
                          {"code_mode": self._code_mode}, RunnerCapabilities("strict", True, "native"))

    async def start(self, req: AgentRequest, invoke: Invoke) -> AgentDone | AgentSuspended:
        messages: Any = [{"role": "user", "content": text} for text in (req.prompt, *req.context)]
        return _outcome(await Runner.run(self._agent(req, invoke), messages, run_config=_config()), req)

    async def resume(self, req: AgentRequest, continuation: bytes, decisions: Mapping[str, bool],
                     invoke: Invoke) -> AgentDone | AgentSuspended:
        agent = self._agent(req, invoke)
        state = await RunState.from_json(agent, json.loads(continuation))
        for item in state.get_interruptions():
            if decisions.get(item.call_id or "", False):
                state.approve(item)
            else:
                state.reject(item)
        return _outcome(await Runner.run(agent, state, run_config=_config(req.steers)), req)

    def _agent(self, req: AgentRequest, invoke: Invoke) -> Agent[None]:
        tools: list[Tool] = [self._tool(tool, invoke) for tool in req.tools]
        if self._code_mode:
            tools.append(ProgrammaticToolCallingTool())
        return Agent(name="unop", model=req.spec.model, tools=tools, output_type=req.output_type)

    def _tool(self, tool: ToolSpec, invoke: Invoke) -> FunctionTool:
        async def run(ctx: ToolContext[Any], arguments: str) -> str:
            caller = getattr(ctx.tool_call, "caller", None)
            result = await invoke(ToolCall(ctx.tool_call_id, tool.name, json.loads(arguments),
                                           "direct" if caller is None or caller.type == "direct" else "program"))
            return json.dumps(result, ensure_ascii=False)

        mutate = tool.risk != "read"
        schema: dict[str, Any] = json.loads(json.dumps(tool.schema))  # the SDK changes the schema in place
        return FunctionTool(name=tool.name, description=str(schema.get("description", "")), params_json_schema=schema, on_invoke_tool=run,
                            needs_approval=mutate,
                            allowed_callers=["direct"] if mutate or not self._code_mode else ["direct", "programmatic"])


def _config(steers: Sequence[str] = ()) -> RunConfig:
    """Make one config for each run: it holds the HTTP client. The SDK sends traces to OpenAI by default.
    Mutating calls are serial (E7). The state of the SDK does not keep the directives, thus each model call gets all."""
    def add(data: CallModelData[Any]) -> ModelInputData:
        directives: Any = [{"role": "user", "content": text} for text in steers]
        return ModelInputData([*data.model_data.input, *directives], data.model_data.instructions)

    return RunConfig(tracing_disabled=True, call_model_input_filter=add if steers else None,
                     tool_execution=ToolExecutionConfig(max_function_tool_concurrency=1))


def _outcome(result: Any, req: AgentRequest) -> AgentDone | AgentSuspended:
    if result.interruptions:
        pending = [ToolCall(item.call_id, item.name, json.loads(item.arguments)) for item in result.interruptions]
        return AgentSuspended(json.dumps(result.to_state().to_json()).encode(), pending)
    usage: dict[str, int] = {"input_tokens": result.context_wrapper.usage.input_tokens,
                             "output_tokens": result.context_wrapper.usage.output_tokens}
    # shortcut: the SDK result does not name the served model, report it when ModelResponse has a model field
    return AgentDone(result.final_output, req.spec.model, usage)
