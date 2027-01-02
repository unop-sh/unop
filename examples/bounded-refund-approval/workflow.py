# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-gates", "unop-opa", "unop-fido2", "unop-codeword"]
# [tool.uv.sources]
# unop = { path = "../../core", editable = true }
# unop-gates = { path = "../../plugins/unop-gates", editable = true }
# unop-opa = { path = "../../plugins/unop-opa", editable = true }
# unop-fido2 = { path = "../../plugins/unop-fido2", editable = true }
# unop-codeword = { path = "../../plugins/unop-codeword", editable = true }
# [tool.unop]
# name = "bounded-refund-approval"
# vars = { payment_id = "pay_1001", amount_cents = 1250 }
# [tool.unop.connections.payments]
# base_url = "https://payments.example.com"
# methods = ["GET", "POST"]
# paths = ["/v1/payments/*", "/v1/refunds"]
# secret_ref = "env://PAYMENTS_TOKEN"
# ///
"""Refund one payment, up to a fixed limit, after an approval. The operator policy decides who must approve."""
from pydantic import BaseModel, Field
from unop import StepContext, Workflow

MAX_REFUND_CENTS = 50_000  # in the code, thus a caller cannot change it. A new limit needs a review of this file

wf = Workflow()


class Refund(BaseModel):
    payment_id: str = Field(pattern=r"^pay_[A-Za-z0-9]{1,32}$")
    amount_cents: int = Field(gt=0, le=MAX_REFUND_CENTS)


class Payment(BaseModel):
    captured_cents: int = Field(ge=0)
    refunded_cents: int = Field(ge=0)


@wf.step("check_refund")
async def check_refund(ctx: StepContext) -> Refund:
    refund = Refund.model_validate(ctx.vars)
    payment = Payment.model_validate((await ctx.request("payments", "GET", f"/v1/payments/{refund.payment_id}")).body)
    if refund.amount_cents > payment.captured_cents - payment.refunded_cents:
        raise ValueError("the refund is larger than the money that is left")
    return refund


@wf.step("settle_refund")
async def settle_refund(ctx: StepContext, refund: Refund) -> str:
    # The first question is for a person: it has the amount in words that are easy to read.
    if not await ctx.approve(f"Refund {refund.amount_cents / 100:.2f} for {refund.payment_id}?"):
        return "not approved: no money moved"
    # The second question is for the exact request. unop sends an Idempotency-Key with it. A repeat of this request has
    # the same key, thus the server can see that it is not a second refund.
    reply = await ctx.request("payments", "POST", "/v1/refunds", irreversible=True, json=refund.model_dump())
    return f"refund {reply.body['id']} is settled"


@wf.main
async def main(ctx: StepContext) -> str:
    return str(await settle_refund(ctx, await check_refund(ctx)))


if __name__ == "__main__":
    wf.cli()
