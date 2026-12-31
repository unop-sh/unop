# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "agent-doctor"
# ///
"""An alert says that an agent is stuck. Read its run, look into its target system, repair it, and wait until it succeeded.

The facts decide, not a guess: a call with an unknown effect becomes 'applied' only if the target system has the ticket.
"""
import asyncio
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from unop import StepContext, Workflow

wf = Workflow()
RUNS = "/api/workspaces/agents/runs"
STATES = {"AgentNeedsOperator": "NEEDS_OPERATOR", "AgentStalled": "RUNNING", "AgentFails": "FAILED"}


class Alert(BaseModel):
    """From outside. The doctor does not repair a different workflow, thus also not itself."""
    model_config = ConfigDict(extra="forbid", strict=True)
    alert: Literal["AgentNeedsOperator", "AgentStalled", "AgentFails"]
    workflow: Literal["ticket-agent"]
    started: str = Field(max_length=40)  # two alerts are never the same delivery


@wf.step("find_run")
async def find_run(ctx: StepContext) -> dict[str, Any]:
    alert = Alert.model_validate(ctx.vars["event"])
    rows = [row for row in (await ctx.request("daemon", "GET", RUNS)).body if row["workflow"] == alert.workflow]
    if alert.alert == "AgentFails":
        rows = rows[:1]  # the newest run. An alert comes again. After a repair, the newest run is good
    found = [row for row in rows if row["state"] == STATES[alert.alert]]
    if not found:
        return {"run_id": None, "alert": alert.alert}  # somebody was faster
    return {"run_id": found[0]["run_id"], "alert": alert.alert}


@wf.step("inspect")
async def inspect(ctx: StepContext) -> dict[str, Any]:
    """Which step stopped, and what its calls did."""
    id = ctx.output("find_run")["run_id"]
    if id is None:
        return {}
    run = (await ctx.request("daemon", "GET", f"{RUNS}/{id}")).body
    events = (await ctx.request("daemon", "GET", f"{RUNS}/{id}/events")).body
    last = run["steps"][-1]
    return {"state": run["state"], "step": last["step"], "error": run["error"], "events": len(events), "last_event": events[-1]["type"],
            "unknown": [{"call_id": call["call_id"], "title": call["request"]["args"]["json"]["title"]} for call in last["calls"] if call["state"] == "UNKNOWN" and call["request"]["op"] == "POST"]}


@wf.step("look_at_desk")
async def look_at_desk(ctx: StepContext) -> dict[str, str]:
    """The proof for each call with an unknown effect."""
    found = {}
    for call in ctx.output("inspect").get("unknown", []):
        ticket = (await ctx.request("desk", "GET", f"/tickets/{call['title']}")).body
        found[call["call_id"]] = "applied" if ticket["exists"] else "failed"
    return found


@wf.step("repair")
async def repair(ctx: StepContext) -> dict[str, Any]:
    """These calls continue the work of the agent. They have no undo here: 'unop rollback' of the run of the agent is the way back."""
    place, facts, seen = ctx.output("find_run"), ctx.output("inspect"), ctx.output("look_at_desk")
    id, alert = place["run_id"], place["alert"]
    if id is None:
        return {"action": "nothing", "run_id": None}
    if alert == "AgentNeedsOperator":
        if not seen:
            raise RuntimeError("no call to settle. A person must look at this run")
        words = "exists. Do not open it again" if "applied" in seen.values() else "did not exist. It is open now"
        await ctx.request("daemon", "POST", f"{RUNS}/{id}/steer", json={"message": f"The ticket {words}."}, irreversible=True)
        await ctx.request("daemon", "POST", f"{RUNS}/{id}/settle", json={"calls": seen}, irreversible=True)
        return {"action": "settle", "run_id": id}
    if alert == "AgentStalled":  # the daemon refuses this if the process still lives
        await ctx.request("daemon", "POST", f"{RUNS}/{id}/resume", json={}, irreversible=True)
        return {"action": "resume", "run_id": id}
    if not (await ctx.request("desk", "GET", "/health")).body["ok"]:
        raise RuntimeError("the desk is still down. A new run would fail too")
    new = (await ctx.request("daemon", "POST", f"{RUNS}/{id}/fork", json={"from": facts["step"]}, irreversible=True)).body
    return {"action": "fork", "run_id": new["run_id"]}


@wf.step("confirm")
async def confirm(ctx: StepContext) -> str:
    done = ctx.output("repair")
    if done["run_id"] is None:
        return "nothing to repair"
    state = ""
    for _ in range(int(ctx.vars["wait_s"])):
        state = (await ctx.request("daemon", "GET", f"{RUNS}/{done['run_id']}")).body["state"]
        if state == "SUCCEEDED":
            return f"{done['action']}: {done['run_id']} succeeded"
        await asyncio.sleep(1)
    raise RuntimeError(f"the run is still {state}")


if __name__ == "__main__":
    wf.cli()
