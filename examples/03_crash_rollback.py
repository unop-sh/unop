# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.uv.sources]
# unop = { path = "../core", editable = true }
# [tool.unop]
# name = "crash-rollback"
# tools = ["create_file"]
# ///
"""A step fails after two mutations. unop undoes them, newest first. Run: uv run examples/03_crash_rollback.py"""
import contextlib
from pathlib import Path
from unop import StepContext, StepFailed, ToolContext, Workflow
from unop.contracts import ToolCall
from unop.defaults.mock_runner import MockAgentRunner

wf = Workflow(runner=MockAgentRunner(output="created", calls=[
    ToolCall("call-1", "create_file", {"name": "first.txt"}), ToolCall("call-2", "create_file", {"name": "second.txt"})]))

@wf.undo("delete_file")
async def delete_file(ctx: StepContext, name: str) -> None:
    Path(name).unlink(missing_ok=True)

@wf.tool(risk="mutate", undo="delete_file")
async def create_file(ctx: ToolContext, name: str) -> str:
    Path(name).write_text("hello", encoding="utf-8")
    return name  # the undo handler gets this value

@wf.step("create_files")
async def create_files(ctx: StepContext) -> None:
    await ctx.agent.run("Create two files.", output_type=str, tools=["create_file"])
    raise RuntimeError("crash after two mutations")

@wf.main
async def main(ctx: StepContext) -> str:
    with contextlib.suppress(StepFailed):
        await create_files(ctx)
    return f"files after the undo: {sorted(p.name for p in Path().glob('*.txt'))}"

if __name__ == "__main__": wf.cli()
