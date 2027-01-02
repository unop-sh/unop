"""One workspace with a workflow that uses each part of the studio."""

from pathlib import Path

COVERED = '''[connections.api]
base_url = "https://api.example.com"
methods = ["GET", "POST", "DELETE"]
paths = ["/v1/*"]
secret_ref = "env://API_TOKEN"
'''  # with these operator rules, no acceptance is necessary
WORKFLOW = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "triage"  # the name
#
# [tool.unop.vars]
# team = "ops"   # who gets it
# limit = 3
# ///
"""Ünïcode before the steps."""
from pydantic import BaseModel
from unop import Workflow

wf = Workflow()


class Verdict(BaseModel):
    risk: str


@wf.undo("close")
async def close(ctx, data):
    await ctx.request("api", "DELETE", f"/v1/items/{data['id']}", irreversible=True)


@wf.step("read", retries=1)  # keep me
async def read(ctx):
    return (await ctx.request("api", "GET", "/v1/items")).body


@wf.step(
    "judge",
    scope="run",  # each run asks again
)
async def judge(ctx):
    return await ctx.agent.run("Is this item a risk?", output_type=Verdict)


async def send(ctx):
    return (await ctx.request("api", "POST", "/v1/items", undo="close", json={"team": ctx.vars["team"]})).body


@wf.step("make")
async def make(ctx):
    return await send(ctx)


@wf.step("done")
async def done(ctx):
    return {"text": "<img src=x onerror='window.pwned=1'>"}
'''
CONFIG = '''# The settings of the workflow
runner = "openai-compat"

[workflow]
name = "triage"

[connections.api]
base_url = "https://api.example.com"  # the test server
methods = ["GET", "POST", "DELETE"]
paths = [
  "/v1/*",  # all items
]
secret_ref = "env://API_TOKEN"

[connections.api.gates]
POST = "ask"

[subflows]
notify = "subflows/notify/workflow.py"
'''
ROUTES = '''[[routes]]
from = "judge"
field = "risk"   # from the model
equals = "low"
to = "done"
'''
HOOKS = '''[[hooks]]
on = "call.before"
match = "POST *"
command = "cat >/dev/null"
'''
NOTIFY = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "notify"
# ///
from unop import Workflow
wf = Workflow()

@wf.step("tell")
async def tell(ctx): return "told"
'''
FIXTURES = '{"agent judge": {"output": {"risk": "high"}}, "POST *": {"body": {"id": 7}, "undo_data": {"id": 7}}}'


def make(home: Path, work: Path) -> None:
    (home / ".config/unop").mkdir(parents=True)
    (work / "triage/subflows/notify").mkdir(parents=True)
    for name, text in {"workflow.py": WORKFLOW, "config.toml": CONFIG, "routes.toml": ROUTES, "hooks.toml": HOOKS, "fixtures.json": FIXTURES,
                       "subflows/notify/workflow.py": NOTIFY}.items():
        (work / "triage" / name).write_text(text)


def accept(path: Path) -> None:
    """What the operator does in a terminal. HOME is the one of the test."""
    from unop import manifest, policy

    found = manifest.load(path)
    policy.accept(policy.Acceptance(found.workflow_path, found.manifest_digest, found.code_digest))
