# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "ticket-agent"
# [tool.unop.connections.desk]
# base_url = "https://desk.example.com"
# methods = ["GET", "POST", "DELETE"]
# paths = ["/health", "/tickets", "/tickets/*"]
# ///
"""An agent that works alone: it plans, opens a ticket, and writes a report. Each of the three can go wrong, see test_self_healing.py."""
import asyncio
from pathlib import Path

from unop import StepContext, Workflow
from unop.contracts import AgentDone, RunnerCapabilities, RunnerSpec


class Model:
    """In place of a real model. Its answer has the directives that it got."""

    def spec(self, model):
        return RunnerSpec("stub", "1", "stub", {}, RunnerCapabilities("strict", False, "restart_step"))

    async def start(self, req, invoke):
        return AgentDone(f"{req.prompt} | {' '.join([*req.context, *req.steers])}", "stub", {})


wf = Workflow(runner=Model())


@wf.undo("close_ticket")
async def close_ticket(ctx: StepContext, data: dict | None) -> None:  # None: somebody settled the call, thus unop has no answer of the server
    await ctx.request("desk", "DELETE", f"/tickets/{ctx.vars['title']}", irreversible=True)


@wf.step("plan")
async def plan(ctx: StepContext) -> str:
    first = Path("hang")
    if first.exists():  # one time only: the test ends this process
        first.unlink()
        Path("hangs").touch()
        await asyncio.sleep(600)
    return await ctx.agent.run("Plan the work")


@wf.step("check_desk")
async def check_desk(ctx: StepContext) -> None:
    if not (await ctx.request("desk", "GET", "/health")).body["ok"]:
        raise RuntimeError("the desk is down")


@wf.step("open_ticket", retries=1)
async def open_ticket(ctx: StepContext) -> str:
    """After somebody settled a call with an unknown effect, this step gets a second attempt. It looks first, thus there is one ticket."""
    title = ctx.vars["title"]
    if not (await ctx.request("desk", "GET", f"/tickets/{title}")).body["exists"]:
        await ctx.request("desk", "POST", "/tickets", json={"title": title}, undo="close_ticket")
    return title


@wf.step("report")
async def report(ctx: StepContext) -> str:
    return await ctx.agent.run(f"Report about {ctx.output('open_ticket')}")
