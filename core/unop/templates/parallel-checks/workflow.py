# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "parallel-checks"
# [tool.unop.connections.health]
# base_url = "https://status.example.com"
# methods = ["GET"]
# paths = ["/health/api", "/health/web", "/health/worker"]
# ///
"""Check three services at the same time, and make one report. It changes nothing, thus it asks nothing."""
import asyncio

from pydantic import BaseModel
from unop import StepContext, Workflow

wf = Workflow()


class Health(BaseModel):
    ok: bool


@wf.step("check_api")
async def check_api(ctx: StepContext) -> Health:
    return Health.model_validate((await ctx.request("health", "GET", "/health/api")).body)


@wf.step("check_web")
async def check_web(ctx: StepContext) -> Health:
    return Health.model_validate((await ctx.request("health", "GET", "/health/web")).body)


@wf.step("check_worker")
async def check_worker(ctx: StepContext) -> Health:
    return Health.model_validate((await ctx.request("health", "GET", "/health/worker")).body)


@wf.main
async def main(ctx: StepContext) -> dict[str, list[str]]:
    results = await asyncio.gather(check_api(ctx), check_web(ctx), check_worker(ctx))
    names = dict(zip(("api", "web", "worker"), results))
    return {"healthy": [name for name, health in names.items() if health.ok], "down": [name for name, health in names.items() if not health.ok]}


if __name__ == "__main__":
    wf.cli()
