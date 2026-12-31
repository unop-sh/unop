# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.uv.sources]
# unop = { path = "../core", editable = true }
# [tool.unop]
# name = "hello-mock"
# tools = ["create_note"]
# ///
"""Policy, approval, replay, and rollback with no API key. Run: uv run examples/01_hello_mock.py"""
from unop import StepContext, ToolContext, Workflow
from unop.contracts import ToolCall
from unop.defaults.mock_runner import MockAgentRunner

NOTES: dict[str, str] = {}
wf = Workflow(runner=MockAgentRunner(
    calls=[ToolCall("call-1", "create_note", {"text": "hello"})], output="note created"))


@wf.undo("undo_create_note")
async def undo_create_note(ctx: StepContext, data: dict[str, str]) -> None:
    NOTES.pop(data["id"], None)


@wf.tool(risk="mutate", undo="undo_create_note")
async def create_note(ctx: ToolContext, text: str) -> dict[str, str]:
    NOTES[ctx.call_id] = text
    ctx.record_undo({"id": ctx.call_id})
    return {"id": ctx.call_id}


@wf.step("write_note")
async def write_note(ctx: StepContext) -> str:
    return str(await ctx.agent.run("Write a note.", output_type=str, tools=["create_note"]))


if __name__ == "__main__":
    wf.cli()
