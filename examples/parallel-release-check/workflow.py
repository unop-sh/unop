# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.uv.sources]
# unop = { path = "../../core", editable = true }
# [tool.unop]
# name = "parallel-release-check"
# vars = { version = "1.4.0" }
# [tool.unop.connections.releases]
# base_url = "https://deploy.example.com"
# methods = ["POST", "DELETE"]
# paths = ["/v1/releases", "/v1/releases/*"]
# secret_ref = "env://DEPLOY_TOKEN"
# [tool.unop.connections.health]
# base_url = "https://status.example.com"
# methods = ["GET"]
# paths = ["/health/api", "/health/web", "/health/worker"]
#
# # After the release, the three checks run at the same time. join = "all" needs a good result from each of them.
# [[tool.unop.routes]]
# from = "release"
# to = ["check_api", "check_web", "check_worker"]
# join = "all"
# join_to = "end"
# ///
"""Start a release, then check three services in parallel. One bad check fails the run, and 'unop rollback' removes the release."""
import re
from typing import Any

from pydantic import BaseModel
from unop import StepContext, Workflow

wf = Workflow()


class Health(BaseModel):
    ok: bool
    version: str


def verify(ctx: StepContext, body: Any) -> Health:
    health = Health.model_validate(body)
    if not health.ok or health.version != ctx.vars["version"]:
        raise RuntimeError(f"not healthy: ok={health.ok}, version={health.version[:40]}")
    return health


@wf.undo("remove_release")
async def remove_release(ctx: StepContext, release: dict[str, Any]) -> None:
    await ctx.request("releases", "DELETE", f"/v1/releases/{release['id']}", irreversible=True)


@wf.step("release")
async def release(ctx: StepContext) -> str:
    version = str(ctx.vars["version"])
    if not re.fullmatch(r"[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}", version):
        raise ValueError("version must be such as 1.4.0")
    reply = await ctx.request("releases", "POST", "/v1/releases", undo="remove_release", json={"version": version})
    return str(reply.body["id"])


@wf.step("check_api")
async def check_api(ctx: StepContext) -> Health:
    return verify(ctx, (await ctx.request("health", "GET", "/health/api")).body)


@wf.step("check_web")
async def check_web(ctx: StepContext) -> Health:
    return verify(ctx, (await ctx.request("health", "GET", "/health/web")).body)


@wf.step("check_worker")
async def check_worker(ctx: StepContext) -> Health:
    return verify(ctx, (await ctx.request("health", "GET", "/health/worker")).body)


if __name__ == "__main__":
    wf.cli()
