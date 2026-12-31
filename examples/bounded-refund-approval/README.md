# A refund with a limit and an approval

**Pays back one customer, never more than your limit, and only after a person says yes.**

## Try it in 15 seconds

In the directory of this repository, after `uv sync --all-packages`:

```bash
uv run unop check examples/bounded-refund-approval/workflow.py --accept
uv run unop run examples/bounded-refund-approval/workflow.py --dry-run --fixtures examples/bounded-refund-approval/fixtures.json
```

The first command shows the plan. Answer `y` to accept this version. The dry run sends nothing. `fixtures.json` has the answers. It treats each question as approved.

## Ask your AI to customize this

Open an assistant that can run commands on your computer in the folder of this repository, and say one sentence, with your own words:

```text
Copy examples/bounded-refund-approval and change it for our refunds in PRODUCT, with a limit of 200 euros.
```

It works on a copy, checks it, tells you what it assumed, and stops. You accept the new version.

**For the assistant:** follow `AGENTS.md`. Keep the limit in the code, the question with the amount in words, `irreversible=True`, and one refund for each run. If the payment system does not support an
`Idempotency-Key`, say so in the report.

## What it does

The workflow reads a payment, asks for an approval, and sends one refund.

- **A hard limit.** `MAX_REFUND_CENTS` is in the code. A larger amount, a wrong payment ID, or more than the money that is left stops the run.
- **Two questions.** `ctx.approve()` asks with the amount in clear words. Then `unop` asks for the exact request. Each question needs its own approval.
- **One settlement.** `unop` sends an `Idempotency-Key` header. If the answer is lost, `unop resume` sends the same request with the same key. For a key that
  it knows, the server must return its first answer and must not pay again.

A new run is a new refund with a new key. Do not start a second run to repeat a refund. Use `uv run unop resume RUN_ID`.

## The real run

The real run needs your payment system. First do the changes below.

```bash
uv run unop run examples/bounded-refund-approval/workflow.py --var payment_id=pay_1001 --var amount_cents=1250
```

## For real use

- In `workflow.py`, change `base_url`, the paths, and the field names of your payment system. Make sure that it supports `Idempotency-Key`.
- Set your limit in `MAX_REFUND_CENTS`.
- Set `PAYMENTS_TOKEN` in the environment.
- Accept the new version with the first command.

## Operator policy

Without a policy, `unop` asks in the terminal, and one `y` is sufficient. With this policy, two of three methods must approve, and one person counts one time: a policy server, a security key, and
a one-time codeword. The workflow cannot change this.

```toml
# ~/.config/unop/policy.toml
approval = "compose"

[plugins.compose]
quorum = { required = 2, drivers = ["opa", "fido2", "codeword"] }

[plugins.opa]
url = "http://127.0.0.1:8181/v1/data/unop/decision"
```

To need all methods, replace the `quorum` line with `all = ["opa", "fido2", "codeword"]`.

- Prepare the methods: [unop-opa](../../plugins/unop-opa/README.md), [unop-fido2](../../plugins/unop-fido2/README.md),
  [unop-codeword](../../plugins/unop-codeword/README.md). Make one codeword for each question: `uv run python -m unop_codeword new`.
- If a method gives no answer, the run waits with exit code 75. `uv run unop resume RUN_ID` asks all methods again.
- If the policy server does not answer, `unop-opa` asks in the terminal. That `y` then counts as the answer of `opa`.
- This policy is for all workflows of your user.
