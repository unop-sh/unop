"""V01_CONTRACT.md section 3.7. Each plugin is in the private HOME and is selected by configuration only."""

import json
import subprocess
import sys

import pytest
from support import SECRET, Sandbox

PLUGIN = '''
import json, os
from pathlib import Path
from unop.contracts import AgentDone, Response, RunnerCapabilities, RunnerSpec, ToolCall, ToolSpec
LOG = Path(os.environ["HOME"]) / "log"
def log(*items):
    with LOG.open("a") as file:
        file.write(json.dumps(items) + "\\n")

class Base:
    def __init__(self, **settings): self.settings = settings

class Bus(Base):
    idempotent = False
    def canonicalize(self, raw): return raw._replace(op=raw.op.upper())
    def classify(self, req): return "read" if req.op == "PEEK" else "mutate"
    async def send(self, req, secret, key, timeout_s):
        log("bus", req.op, req.target, secret, self.settings)
        if self.settings.get("lose"): return Response("", "unknown", None, "lost")
        return Response("", "applied", None, {"echo": secret})

class Vault(Base):
    def resolve(self, ref, *, origin):
        log("vault", ref, origin, self.settings)
        return "vault-s3cret-value"

class Code(Base):
    async def ask(self, action):
        word = Path(os.environ["HOME"]) / "word"
        return word.read_text() == self.settings["word"] if word.exists() else None

class Sink(Base):
    async def emit(self, seq, type, payload):
        if self.settings.get("fail"): raise RuntimeError("sink is down")
        log("event", seq, type, payload)

class Memory(Base):
    async def hydrate(self, scope, req):
        log("hydrate", scope.workflow, scope.step_id)
        return req.prompt + " +memory", [*req.context, "earlier fact"]
    async def dehydrate(self, scope, req, output): log("dehydrate", req.prompt, output)

class Kit(Base):
    async def tools(self):
        return [ToolSpec("peek", {"type": "object"}, "read", None), ToolSpec("poke", {"type": "object"}, "mutate", None)]
    async def call(self, name, args, key):
        log("kit", name, args)
        return "poked"

class Model(Base):
    def spec(self, model): return RunnerSpec("model", "1", "m", {}, RunnerCapabilities("strict", False, "restart_step"))
    async def start(self, req, invoke):
        log("model", req.prompt, list(req.context))
        for index, tool in enumerate(req.tools): await invoke(ToolCall(str(index), tool.name, {"x": 1}))
        return AgentDone(self.settings.get("say", "ok"), "m", {})

class Twice(Base):
    async def listen(self, dispatch):
        for number in (1, 2): log("result", await dispatch({"number": number}))
'''
IDS = {"connection:bus": "Bus", "secret:safe": "Vault", "approval:code": "Code", "events:sink": "Sink",
       "session:memory": "Memory", "tools:kit": "Kit", "runner:model": "Model", "trigger:twice": "Twice"}
BUS = '''# [tool.unop.connections.bus]
# type = "bus"
# base_url = "mq://broker:1414"
# methods = ["PEEK", "PUT"]
# paths = ["orders *"]
# secret_ref = "safe://kv/mq#token"
'''
RULE = BUS.replace("# ", "").replace("tool.unop.", "")


@pytest.fixture
def box(sandbox: Sandbox) -> Sandbox:
    for provides, name in IDS.items():
        directory = sandbox.home / ".config/unop/plugins" / name.lower()
        directory.mkdir(parents=True)
        (directory / f"seam_{name.lower()}.py").write_text(PLUGIN)
        (directory / "plugin.toml").write_text(
            f'[plugin]\nprovides = ["{provides}"]\nentrypoint = "seam_{name.lower()}:{name}"\n')
    return sandbox


def log(box: Sandbox, kind: str) -> list[list[object]]:
    path = box.home / "log"
    rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    return [row[1:] for row in rows if row[0] == kind]


def operator(box: Sandbox, text: str) -> None:
    """Put top-level keys before the first table."""
    keys, _, tables = ("\n" + text).partition("\n[")
    box.policy.write_text(keys + "\n" + box.policy.read_text() + ("[" + tables if tables else ""))


def step(body: str) -> str:
    return f'@wf.step("work")\nasync def work(ctx):\n    {body}\n'


PEEK = step('return (await ctx.request("bus", "peek", "orders new")).body')
PUT = step('return (await ctx.request("bus", "put", "orders new", irreversible=True)).body')


def test_connection_and_secret(box: Sandbox) -> None:
    operator(box, '[plugins.bus]\nqueue = "Q1"\n' + RULE)
    box.write(PEEK, extra=BUS)
    result = box.run()
    assert result.json["output"] == {"echo": "[REDACTED]"}
    assert log(box, "vault") == [["safe://kv/mq#token", "mq://broker:1414", {}]]
    assert log(box, "bus") == [["PEEK", "mq://broker:1414/orders new", "vault-s3cret-value", {"queue": "Q1"}]]
    assert b"vault-s3cret-value" not in box.db.read_bytes()


@pytest.mark.parametrize("old, new", [
    ('type = "bus"\n', ""), ("orders *", "audit *"), ('"PEEK", ', ""), ("mq://broker:1414", "mq://broker:1415"),
    ("mq://broker:1414", "mq://broke"), ("mq#token", "mq#other")])
def test_connection_rule_of_the_operator_restricts(box: Sandbox, old: str, new: str) -> None:
    operator(box, RULE.replace(old, new))
    box.write(PEEK, extra=BUS)
    assert box.run().json["state"] == "FAILED"
    assert log(box, "bus") == []


@pytest.mark.parametrize("operand", ["orders ../x", "orders\\nnew", "audit new"])
def test_connection_operand_is_checked(box: Sandbox, operand: str) -> None:
    operator(box, RULE)
    box.write(PEEK.replace("orders new", operand.replace("../x", "a/../x")), extra=BUS)
    assert box.run().json["state"] == "FAILED"
    assert log(box, "bus") == []


def test_unknown_effect_is_not_repeated_if_the_driver_is_not_idempotent(box: Sandbox) -> None:
    operator(box, "[plugins.bus]\nlose = true\n" + RULE + 'gates = { PUT = "allow" }\n')
    box.write(PUT, extra=BUS)
    run = box.run().json
    assert run["state"] == "NEEDS_OPERATOR"
    assert box.cli("resume", run["run_id"], "--json").json["state"] == "NEEDS_OPERATOR"
    assert len(log(box, "bus")) == 1


def test_check_shows_a_plugin_connection(box: Sandbox) -> None:
    operator(box, RULE)
    box.write(PUT, extra=BUS)
    plan = box.cli("check", str(box.workflow), "--json").json
    assert plan["requests"][-1]["target"] == "mq://broker:1414/orders new" and plan["requests"][-1]["gate"] == "ask"
    assert log(box, "bus") == []


def test_approval_driver_decides(box: Sandbox) -> None:
    operator(box, 'approval = "code"\n[plugins.code]\nword = "right"\n')
    box.write(step('return (await create(ctx, "a")).body'))
    run = box.run()
    assert run.code == 75
    approval = run.json["approvals"][0]["approval_id"]
    assert box.cli("approve", approval).code == 1  # it would go around the driver
    assert box.cli("resume", run.json["run_id"], "--json").code == 75
    (box.home / "word").write_text("right")
    assert box.cli("resume", run.json["run_id"], "--json").json["state"] == "SUCCEEDED"
    assert box.api.applied == ["a"]


def test_approval_driver_can_deny(box: Sandbox) -> None:
    operator(box, 'approval = "code"\n[plugins.code]\nword = "right"\n')
    (box.home / "word").write_text("wrong")
    box.write(step('return (await create(ctx, "a")).body'))
    assert box.run().json["state"] == "FAILED"
    assert box.api.applied == []


def test_author_cannot_select_the_approval_driver(box: Sandbox) -> None:
    box.write(step("return 1"))
    text = box.workflow.read_text().replace('# name = "sample"', '# name = "sample"\n# approval = "code"')
    box.workflow.write_text(text)
    box.accept()
    result = box.run()
    assert result.code == 1 and "approval" in result.err


def test_event_sink_gets_each_event_one_time_without_secrets(box: Sandbox) -> None:
    operator(box, 'events = ["sink"]\n')
    box.write(step('return (await create(ctx, "a")).body'))
    run = box.succeed()
    rows = box.rows("SELECT seq, type FROM events WHERE run_id = ? ORDER BY seq", run)
    events = log(box, "event")
    assert [(seq, type) for seq, type, _ in events] == [(row["seq"], row["type"]) for row in rows]
    waiting = next(payload for _, type, payload in events if type == "call.WAITING_APPROVAL")
    assert isinstance(waiting, dict)
    assert waiting["approval"].startswith("ap-") and waiting["step"] == "work" and waiting["request"]["op"] == "POST"
    assert SECRET not in (box.home / "log").read_text()


def test_failed_sink_does_not_change_the_run(box: Sandbox) -> None:
    operator(box, 'events = ["sink"]\n[plugins.sink]\nfail = true\n')
    box.write(step("return 1"))
    done = box.run()
    assert done.code == 0, done.err
    result = done.json
    assert [row["status"] for row in result["trace"]] == ["WARNING"]


def manifest(box: Sandbox, body: str, keys: str) -> None:
    box.write(body)
    box.workflow.write_text(box.workflow.read_text().replace('# name = "sample"', f'# name = "sample"\n{keys}'))
    box.accept()


AGENT = step('return await ctx.agent.run("go", tools=TOOLS)')


def test_session_supplies_context_one_time(box: Sandbox) -> None:
    box.policy.write_text(box.policy.read_text().replace('["create_item"]', '["create_item", "kit__poke"]'))
    manifest(box, AGENT.replace("TOOLS", '["kit__poke"]'), '# runner = "model"\n# session = "memory"')
    box.workflow.write_text(box.workflow.read_text().replace('["create_item"]', '["create_item", "kit__poke"]'))
    box.accept()
    run = box.succeed()
    assert log(box, "hydrate") == [["sample", "work"]]
    assert log(box, "model") == [["go +memory", ["earlier fact"]]] * 2  # restart_step: the same text after the resume
    assert log(box, "dehydrate") == [["go +memory", "ok"]]
    assert log(box, "kit") == [["poke", {"x": 1}]]
    assert box.cli("replay", run, "--mode", "verify", "--json").json["result"] == "MATCH"
    assert len(log(box, "hydrate")) == 1


def test_plugin_tool_needs_each_layer(box: Sandbox) -> None:
    manifest(box, AGENT.replace("TOOLS", '["kit__peek"]'), '# runner = "model"')
    assert box.run().json["state"] == "FAILED"
    assert log(box, "kit") == []


def test_author_table_configures_a_plugin_but_cannot_replace_the_operator_table(box: Sandbox) -> None:
    table = '# [tool.unop.plugins.model]\n# say = "author"\n'
    body = AGENT.replace("TOOLS", "[]")
    box.write(body, extra=table)
    box.workflow.write_text(box.workflow.read_text().replace('# name = "sample"', '# name = "sample"\n# runner = "model"'))
    assert box.run().code == 77  # the operator has no such table: the operator must accept this version
    box.accept()
    assert box.run().json["output"] == "author"
    operator(box, '[plugins.model]\nsay = "operator"\n')
    assert box.run().json["output"] == "operator"


def test_trigger_starts_runs_with_a_payload(box: Sandbox) -> None:
    manifest(box, step('return [ctx.vars["event"]["number"], ctx.vars.get("team")]'),
             '# trigger = "twice"\n# vars = { team = "ops" }')
    done = box.cli("listen", str(box.workflow))
    assert done.code == 0, done.err
    assert [result["output"] for [result] in log(box, "result")] == [[1, "ops"], [2, "ops"]]  # type: ignore[index]


def test_vars_survive_a_resume(box: Sandbox) -> None:
    box.write(step('return (await create(ctx, ctx.vars["item"])).body'))
    run = box.cli("run", str(box.workflow), "--json", "--var", "item=b").json
    box.decide_all()
    assert box.cli("resume", run["run_id"], "--json").json["state"] == "SUCCEEDED"
    assert box.api.applied == ["b"]


def test_vars_need_a_json_object(box: Sandbox) -> None:
    box.write(step("return 1"))
    (box.work / "bad.json").write_text("[1]")
    result = box.cli("run", str(box.workflow), "--vars", "bad.json")
    assert result.code == 1 and "Traceback" not in result.err


def test_outputs_directory(box: Sandbox) -> None:
    manifest(box, step('ctx.output_path("a.txt").write_text("x")'), '# outputs = "deliver/latest"')
    assert box.run().json["state"] == "SUCCEEDED"
    assert (box.work / "deliver/latest/a.txt").read_text() == "x"


def test_init_writes_one_file(box: Sandbox) -> None:
    before = {path.name for path in box.work.iterdir()}
    assert box.cli("init", "hello.py").code == 0
    assert {path.name for path in box.work.iterdir()} - before == {"hello.py"}
    assert box.cli("check", "hello.py").code == 0
    assert box.cli("init", "hello.py").code == 1


def test_wrong_plugin_setting_gives_one_sentence(box: Sandbox) -> None:
    operator(box, 'approval = "absent"\n')
    box.write(step("return 1"))
    done = subprocess.run([sys.executable, "-m", "unop.cli", "run", str(box.workflow)], cwd=box.work, env=box.env,
                          capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert done.returncode == 1 and "approval:absent" in done.stderr and "Traceback" not in done.stderr
