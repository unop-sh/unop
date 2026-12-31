# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-mail", "unop-openai-compat"]
# [tool.uv.sources]
# unop = { path = "../../core", editable = true }
# unop-mail = { path = "../../plugins/unop-mail", editable = true }
# unop-openai-compat = { path = "../../plugins/unop-openai-compat", editable = true }
# [tool.unop]
# name = "webhook-ops-digest"
# runner = "openai-compat"
# model = "example-model"
# [tool.unop.webhook]
# enabled = true
# name = "ops-digest"
# secret_ref = "env://DIGEST_HOOK_SECRET"
# [tool.unop.connections.mail]
# type = "smtp"
# base_url = "smtps://smtp.example.com"
# methods = ["SEND"]
# paths = ["ops@example.com"]
# secret_ref = "env://SMTP_LOGIN"
# [tool.unop.plugins.smtp]
# sender = "unop@example.com"
#
# # An example event, for a run without a webhook. A webhook replaces it.
# [[tool.unop.vars.event.alerts]]
# host = "db-1"
# severity = "high"
# text = "The disk is 91 % full."
# ///
"""A signed webhook brings a list of alerts. A model writes a short digest. The digest goes by mail to one fixed address."""
from typing import Literal

from pydantic import BaseModel, Field
from unop import StepContext, Workflow

wf = Workflow()


class Alert(BaseModel):
    host: str = Field(pattern=r"^[a-z0-9-]{1,63}$")
    severity: Literal["low", "high"]
    text: str = Field(max_length=500)


class Event(BaseModel):
    alerts: list[Alert] = Field(min_length=1, max_length=50)


class Digest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


@wf.step("write_digest")
async def write_digest(ctx: StepContext, event: Event) -> Digest:
    # The alerts come from outside. The model gets them as context, not in the instruction. It has no tools.
    digest: Digest = await ctx.agent.run("Write a digest of these alerts in five sentences or fewer. Start with the high severity.",
                                         context=[alert.model_dump_json() for alert in event.alerts], output_type=Digest)
    return digest


@wf.step("send_digest")
async def send_digest(ctx: StepContext, event: Event, digest: Digest) -> str:
    # The code writes the address and the subject. The model writes only the text of the mail.
    high = sum(alert.severity == "high" for alert in event.alerts)
    await ctx.request("mail", "SEND", "ops@example.com", irreversible=True,
                      subject=f"Ops digest: {len(event.alerts)} alerts, {high} high", text=digest.text)
    return "sent"


@wf.main
async def main(ctx: StepContext) -> str:
    event = Event.model_validate(ctx.vars["event"])
    return str(await send_digest(ctx, event, await write_digest(ctx, event)))


if __name__ == "__main__":
    wf.cli()
