# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.uv.sources]
# unop = { path = "../core", editable = true }
# [tool.unop]
# name = "http-triage"
# [tool.unop.connections.tickets]
# base_url = "https://api.example.com"
# methods = ["GET", "POST"]
# paths = ["/v1/tickets/*"]
# secret_ref = "env://TICKETS_TOKEN"
# ///
"""Scoped GET, agent triage, and gated POST. Set your API first. Run: uv run examples/02_http_triage.py"""
from typing import Literal

from pydantic import BaseModel
from unop import StepContext, Workflow
from unop.defaults.mock_runner import MockAgentRunner

class Triage(BaseModel):
    severity: Literal["low", "high"]
    summary: str

# To use a model, install unop-openai, add 'from unop_openai import OpenAIRunner', and change this line: wf = Workflow(runner=OpenAIRunner())
wf = Workflow(runner=MockAgentRunner(output={"severity": "high", "summary": "The disk is full."}))

@wf.step("triage_ticket")
async def triage_ticket(ctx: StepContext) -> Triage:
    ticket = await ctx.request("tickets", "GET", "/v1/tickets/42")
    triage: Triage = await ctx.agent.run(f"Triage this ticket: {ticket.body}", output_type=Triage)
    await ctx.request("tickets", "POST", "/v1/tickets/42/notes", irreversible=True, json=triage.model_dump())
    return triage

if __name__ == "__main__":
    wf.cli()
