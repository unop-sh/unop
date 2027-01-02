"""The page of a pyramid in a real browser: 4 real hubs below one real hub, 100 servers, and one of them is a real daemon with a real workflow."""

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

pytest.importorskip("unop_studio")
HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
from test_enterprise import Program, program, token, wait  # noqa: E402, F401
from test_federation import make_hub, table  # noqa: E402

REGIONS = ("emea", "amer", "apac", "latam")
RESTOCK = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "restock"
# ///
"""Order goods that are low, and tell the team."""
from unop import StepContext, Workflow

wf = Workflow()


@wf.undo("cancel_order")
async def cancel_order(ctx: StepContext, data: dict | None) -> None:
    await ctx.request("shop", "DELETE", f"/v1/orders/{ctx.run_id}", irreversible=True)


@wf.step("stock", retries=2)
async def stock(ctx: StepContext) -> dict:
    return (await ctx.request("shop", "GET", "/v1/stock")).body


@wf.step("price")
async def price(ctx: StepContext) -> dict:
    return (await ctx.request("shop", "GET", "/v1/price")).body


@wf.step("order", retries=1)
async def order(ctx: StepContext) -> dict:
    """Look first: after a lost answer, the order can exist."""
    if (await ctx.request("shop", "GET", f"/v1/orders/{ctx.run_id}")).body["exists"]:
        return {"id": ctx.run_id, "seen": True}
    if ctx.vars.get("lose") == "yes":
        return (await ctx.request("shop", "POST", "/v1/lost", json={"id": ctx.run_id}, undo="cancel_order")).body
    return (await ctx.request("shop", "POST", "/v1/orders", json={"id": ctx.run_id}, undo="cancel_order")).body


@wf.step("tell")
async def tell(ctx: StepContext) -> str:
    await ctx.request("shop", "POST", "/v1/messages", json={"text": "ordered"}, irreversible=True)
    return "told"
'''
CONFIG = 'packs = ["packs/shop.toml"]\n[workflow]\nname = "restock"\n'
ROUTES = '[[routes]]\nfrom = "stock"\nfield = "low"\nequals = true\nto = ["price", "order"]\njoin = "all"\njoin_to = "tell"\n\n[[routes]]\nfrom = "stock"\nto = "end"\n'
CONNECTION = '[connections.shop]\nbase_url = "http://127.0.0.1:{port}"\nmethods = ["GET", "POST", "DELETE"]\npaths = ["/v1/*"]\ngates = {{ POST = "{gate}" }}\n'


def test_a_pyramid_of_100_servers_in_a_browser(program: Callable[..., Program], tmp_path: Path) -> None:  # noqa: F811
    if not (node := shutil.which("node")):
        pytest.skip("Node is not installed")
    with subprocess.Popen([sys.executable, HERE / "many.py", "99"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as many:
        try:
            assert many.stdout
            ports = json.loads(many.stdout.readline())
            shop: Program = program("shop", "unop_daemon.server", "--port", "0")
            folder = shop.root / "restock"
            (folder / "packs").mkdir(parents=True)
            for name, text in {"workflow.py": RESTOCK, "config.toml": CONFIG, "routes.toml": ROUTES, "packs/shop.toml": CONNECTION.format(port=ports["shop"], gate="ask")}.items():
                (folder / name).write_text(text)
            (shop.config / "policy.toml").write_text('tools = ["note"]\n' + CONNECTION.format(port=ports["shop"], gate="ask") + "allow_private_network = true\nallow_insecure_http = true\n")
            (shop.config / "daemon.toml").write_text('[ui.panels.studio]\ntitle = "Studio"\n')  # the hub reads the graph from this server
            shop.start()
            (tmp_path / "stand-in.token").write_text("stand-in-0123456789-0123456789")
            hubs = {}
            for index, region in enumerate(REGIONS):
                nodes = "".join(f'[nodes.{region}-{number:02}]\nurl = "http://127.0.0.1:{port}"\ntoken_ref = "file://{tmp_path}/stand-in.token"\n' for number, port in enumerate(ports["nodes"][index::4]))
                hubs[region] = make_hub(program, region, nodes + (table("shop", shop) if region == "emea" else ""))
            world = make_hub(program, "world", '[ui.panels.studio]\ntitle = "Studio"\nactions = ["dry-run", "approve"]\n[users.mara]\ntoken_ref = "env://OPERATOR"\nrole = "admin"\n' + "".join(table(name, hub, "hub") for name, hub in hubs.items()))
            wait(lambda: sum(row["reachable"] for row in world.send("GET", "/api/nodes")[1] if row["kind"] == "server") == 94, 60)
            result = subprocess.run([node, HERE / "fleet.mjs"], capture_output=True, text=True, timeout=300, env=os.environ | {
                "UNOP_URL": f"http://127.0.0.1:{world.port}", "UNOP_TOKEN": token("operator")})
            actors = shop.actors() if result.returncode == 0 else {}
        finally:
            many.kill()
    if result.returncode == 77:
        pytest.skip(result.stderr)
    assert result.returncode == 0, result.stdout + result.stderr
    print(result.stdout)
    assert actors["approval.GRANTED"].startswith("hub/mara "), actors  # the name goes through two hubs
