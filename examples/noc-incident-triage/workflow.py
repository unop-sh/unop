# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-ssh"]
# [tool.uv.sources]
# unop = { path = "../../core", editable = true }
# unop-ssh = { path = "../../plugins/unop-ssh", editable = true }
# [tool.unop]
# name = "noc-incident-triage"
# vars = { alert_id = "1001" }
# [tool.unop.connections.alerts]
# base_url = "https://alerts.example.com"
# methods = ["GET"]
# paths = ["/v1/alerts/*"]
# secret_ref = "env://ALERTS_TOKEN"
# [tool.unop.connections.bastion]
# type = "ssh"
# base_url = "ssh://ops@bastion.example.com"
# methods = ["EXEC"]
# paths = ["ping -c 3 *.example.com", "nc -z -w 5 *.example.com 443"]
# [tool.unop.connections.balancer]
# base_url = "https://balancer.example.com"
# methods = ["GET", "POST", "DELETE"]
# paths = ["/v1/pools/web", "/v1/pools/web/drains", "/v1/pools/web/drains/*"]
# secret_ref = "env://BALANCER_TOKEN"
# ///
"""An alert names a web server. Test it over SSH. If it is down, take it out of the load balancer."""
import re
from typing import Any, Literal

from pydantic import BaseModel
from unop import StepContext, Workflow

wf = Workflow()


class Alert(BaseModel):
    # A person can write the text of an alert. Only these two names can get into a command.
    host: Literal["web-1", "web-2"]


class Diagnosis(BaseModel):
    ping_works: bool
    port_open: bool


@wf.step("fetch_alert")
async def fetch_alert(ctx: StepContext) -> Alert:
    alert_id = str(ctx.vars["alert_id"])
    if not re.fullmatch(r"[0-9]{1,12}", alert_id):
        raise ValueError("alert_id must be a number")
    return Alert.model_validate((await ctx.request("alerts", "GET", f"/v1/alerts/{alert_id}")).body)


@wf.step("diagnose")
async def diagnose(ctx: StepContext, alert: Alert) -> Diagnosis:
    # unop cannot know that a command only reads. Thus an SSH command is "irreversible" and asks, until the operator permits it.
    ping = await ctx.request("bastion", "EXEC", f"ping -c 3 {alert.host}.example.com", irreversible=True)
    port = await ctx.request("bastion", "EXEC", f"nc -z -w 5 {alert.host}.example.com 443", irreversible=True)
    return Diagnosis(ping_works=ping.body["exit_code"] == 0, port_open=port.body["exit_code"] == 0)


@wf.undo("put_back")
async def put_back(ctx: StepContext, drain: dict[str, Any]) -> None:
    await ctx.request("balancer", "DELETE", f"/v1/pools/web/drains/{drain['id']}", irreversible=True)


@wf.step("take_out")
async def take_out(ctx: StepContext, alert: Alert) -> str:
    await ctx.request("balancer", "POST", "/v1/pools/web/drains", undo="put_back", json={"host": alert.host})
    pool = await ctx.request("balancer", "GET", "/v1/pools/web")
    if pool.body["active"] < 1:  # the step fails, and unop calls put_back immediately
        raise RuntimeError("no active server is left in the pool")
    return f"{alert.host} is out of the pool. A person must repair it"


@wf.main
async def main(ctx: StepContext) -> str:
    alert = await fetch_alert(ctx)
    diagnosis = await diagnose(ctx, alert)
    if diagnosis.port_open:
        return f"{alert.host} answers. Nothing changed"
    return str(await take_out(ctx, alert))


if __name__ == "__main__":
    wf.cli()
