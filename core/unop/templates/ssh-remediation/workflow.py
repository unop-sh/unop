# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-ssh"]
# [tool.unop]
# name = "ssh-remediation"
# # Two connections to one server: the operator can permit the one that only reads, with gates = { EXEC = "allow" }.
# [tool.unop.connections.look]
# type = "ssh"
# base_url = "ssh://ops@web-1.example.com"
# methods = ["EXEC"]
# paths = ["systemctl is-active nginx"]
# [tool.unop.connections.repair]
# type = "ssh"
# base_url = "ssh://ops@web-1.example.com"
# methods = ["EXEC"]
# paths = ["sudo systemctl restart nginx"]
# ///
"""Look at a service over SSH. If it is down, restart it after your approval, and look again. A real run needs the plugin unop-ssh."""
from unop import StepContext, Workflow

wf = Workflow()


async def active(ctx: StepContext) -> bool:
    # unop cannot know that a command only reads. Thus it asks, until the operator permits it.
    reply = await ctx.request("look", "EXEC", "systemctl is-active nginx", irreversible=True)
    return reply.body["exit_code"] == 0


@wf.step("look")
async def look(ctx: StepContext) -> bool:
    return await active(ctx)


@wf.step("repair")
async def repair(ctx: StepContext) -> str:
    if ctx.output("look"):
        return "nginx is active. Nothing changed"
    reply = await ctx.request("repair", "EXEC", "sudo systemctl restart nginx", irreversible=True)
    if reply.body["exit_code"] != 0:
        raise RuntimeError("the restart failed")
    return "restarted"


@wf.step("confirm")
async def confirm(ctx: StepContext) -> str:
    if not await active(ctx):
        raise RuntimeError("nginx is still down. A person must look at the server")
    return str(ctx.output("repair"))


if __name__ == "__main__":
    wf.cli()
