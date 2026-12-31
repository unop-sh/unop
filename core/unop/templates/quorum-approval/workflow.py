# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "quorum-approval"
# vars = { payment = "pay-1001", amount = 250 }
# [tool.unop.connections.payments]
# base_url = "https://payments.example.com"
# methods = ["GET", "POST"]
# paths = ["/v1/payments/*"]
# secret_ref = "env://PAYMENTS_TOKEN"
# ///
"""Release a payment. The code has a limit, and the operator policy can demand two different persons.

One person approves by default. For two of three, install unop-gates and unop-fido2, and write this in the operator policy
(~/.config/unop/policy.toml). It is then the rule for each workflow of this user, and a workflow cannot change it:

    approval = "compose"
    [plugins.compose]
    quorum = { required = 2, drivers = ["terminal", "terminal", "fido2"] }

'unop docs gates' shows the other gates and who counts as a person.
"""
import re

from pydantic import BaseModel
from unop import StepContext, Workflow

LIMIT = 1000  # a payment above this amount is never released here

wf = Workflow()


class Payment(BaseModel):
    id: str
    amount: int
    state: str


@wf.step("check")
async def check(ctx: StepContext) -> Payment:
    name = str(ctx.vars["payment"])
    if not re.fullmatch(r"pay-[0-9]{1,12}", name):
        raise ValueError("payment must be such as pay-1001")
    payment = Payment.model_validate((await ctx.request("payments", "GET", f"/v1/payments/{name}")).body)
    if payment.id != name or payment.amount != ctx.vars["amount"] or payment.amount > LIMIT or payment.state != "open":
        raise RuntimeError(f"not released: the amount is {payment.amount}, and the state is {payment.state[:40]}")
    return payment


@wf.step("release")
async def release(ctx: StepContext) -> str:
    payment = ctx.output("check")
    # The approval shows this exact request. Money that is sent does not come back: irreversible=True.
    await ctx.request("payments", "POST", f"/v1/payments/{payment['id']}/release", irreversible=True, json={"amount": payment["amount"]})
    return f"{payment['id']} is released"


if __name__ == "__main__":
    wf.cli()
