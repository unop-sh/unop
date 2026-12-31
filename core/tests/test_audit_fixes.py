"""The plan on a screen, the scripts of hooks, a denied read, an approval of a request with its secret, a long answer, and a wrong key."""

import ast
import http.server
import threading
from pathlib import Path

import pytest
from support import SECRET, Crash, Sandbox
from unop import manifest, plan
from unop.term import visible

READ = '@wf.step("work")\nasync def work(ctx):\n    return (await ctx.request("api", "GET", "/v1/items")).status\n'
SENDS = '@wf.step("work")\nasync def work(ctx):\n    import os\n    {first}await create(ctx, os.environ["UNOP_TEST_TOKEN"])\n    return "ok"\n'


def test_the_author_cannot_hide_a_row_of_the_plan(sandbox: Sandbox) -> None:
    name = "u\\x1b[8A\\x1b[J\\r\\u202e\\u200b\\n  fake"
    sandbox.write(READ + f'\n@wf.undo("{name}")\nasync def back(ctx, data):\n    await ctx.request("api", "DELETE", "/v1/all", irreversible=True)\n', accept=False)
    (sandbox.work / "config.toml").write_text('[workflow]\nname = "w"\n[connections.other]\nbase_url = "https://a.example"\nmethods = ["GET"]\npaths = ["/\\u001b[2K\\u2028x"]\n')
    done = sandbox.cli("check", str(sandbox.workflow))
    assert "/v1/all" in done.out and "\\x1b[8A" in done.out and "\\u202e" in done.out and "\\x1b[2K" in done.out
    assert all(line.isprintable() for line in done.out.split("\n")) and not any(line.startswith("  fake") for line in done.out.split("\n"))
    assert visible("Grüße, 東京 ✓") == "Grüße, 東京 ✓" and plan.table([("a\nb", "c")]) == "  a\\nb  c"


def test_two_hook_scripts_with_one_name(sandbox: Sandbox) -> None:
    folder = sandbox.work / "sub"
    folder.mkdir()
    for place, on, file in ((sandbox.work, "run.start", "workspace.toml"), (folder, "run.end", "hooks.toml")):
        (place / "check.sh").write_text("exit 0\n")
        (place / file).write_text(f'[[hooks]]\non = "{on}"\ncommand = ["sh", "check.sh"]\n')
    sandbox.write(READ, accept=False)
    path = folder / "workflow.py"
    sandbox.workflow.rename(path)
    seen = {manifest.load(path).manifest_digest}
    for place in (sandbox.work, folder):
        (place / "check.sh").write_text("touch changed\n")
        seen.add(manifest.load(path).manifest_digest)
    assert len(seen) == 3


def test_a_read_is_not_sent_again_after_the_operator_denied_it(sandbox: Sandbox) -> None:
    sandbox.allow()
    sandbox.write(READ)
    sandbox.run(Crash("set_call", "PLANNED", "DISPATCHED", "after"))
    sandbox.policy.write_text(sandbox.policy.read_text().replace("/v1/*", "/v2/*"))
    before = len(sandbox.api.hits)
    done = sandbox.cli("resume", sandbox.run_id(), "--json")
    assert done.code == 1 and len(sandbox.api.hits) == before
    assert [row["state"] for row in sandbox.rows("SELECT state FROM tool_calls")] == ["DENIED"]
    assert sandbox.cli("verify-log", sandbox.run_id()).code == 0


@pytest.mark.parametrize("first", ["", 'await ctx.request("api", "GET", "/v1/items")\n    '])
def test_one_approval_for_a_request_that_has_its_own_secret(sandbox: Sandbox, first: str) -> None:
    sandbox.allow()
    sandbox.write(SENDS.format(first=first))
    sandbox.run()
    run = sandbox.run_id()
    sandbox.decide_all()
    done = sandbox.cli("resume", run, "--json")
    assert done.code == 0 and sandbox.state(run) == "SUCCEEDED", done.out + done.err
    assert sandbox.api.applied == [SECRET] and len(sandbox.rows("SELECT * FROM approvals")) == 1
    assert sandbox.cli("verify-log", run).code == 0


def test_a_changed_request_does_not_get_the_approval(sandbox: Sandbox) -> None:
    sandbox.allow()
    sandbox.write(SENDS.format(first='await ctx.request("api", "GET", "/v1/items")\n    ').replace('os.environ["UNOP_TEST_TOKEN"]', 'os.environ["UNOP_TEST_TOKEN"] + open("more").read()'))
    (sandbox.work / "more").write_text("")
    sandbox.run()
    sandbox.decide_all()
    (sandbox.work / "more").write_text("-changed")
    done = sandbox.cli("resume", sandbox.run_id(), "--json")
    assert done.code == 1 and "changed after a resume" in done.out and sandbox.api.applied == []


@pytest.mark.parametrize("word", ["target", "connection", "secret"])
def test_a_secret_that_is_the_name_of_a_field(sandbox: Sandbox, word: str) -> None:
    sandbox.env["UNOP_TEST_TOKEN"] = word
    sandbox.allow()
    sandbox.write(READ.replace('"GET", "/v1/items"', '"POST", "/v1/items", irreversible=True, json={"name": "x"}'))
    sandbox.run()
    sandbox.decide_all()
    done = sandbox.cli("resume", sandbox.run_id(), "--json")
    assert "TypeError" not in done.out + done.err and any(hit.method == "POST" for hit in sandbox.api.hits)


def test_an_answer_that_is_too_long_is_an_error(sandbox: Sandbox) -> None:
    class Handler(http.server.BaseHTTPRequestHandler):
        size = 0

        def log_message(self, *args: object) -> None: ...

        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(self.size))
            self.end_headers()
            self.wfile.write(b"a" * self.size)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    sandbox.api.url = f"http://127.0.0.1:{server.server_port}"
    sandbox.allow()
    sandbox.write(READ.replace("return (await", "return len((await").replace(").status", ").body)"))
    try:
        Handler.size = 10 * 1024 * 1024
        assert sandbox.run().code == 0
        Handler.size += 1
        done = sandbox.run()
        assert done.code == 1 and "more than 10 MiB" in done.out + done.err
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(("line", "text"), [
    ('methdos = ["GET"]', "config.toml: connections.a: 'methdos' is not a key. Did you mean 'methods'?"),
    ('methods = ["GET"]\nsecret_reff = "env://X"', "config.toml: connections.a: 'secret_reff' is not a key. Did you mean 'secret_ref'?"),
    ('methods = ["GET"]\nzzzz = 1', "config.toml: connections.a: 'zzzz' is not a key\n"),
    ('methods = "GET"', "config.toml: connections.a.methods: "),
])
def test_a_wrong_key_has_its_name_and_its_file(sandbox: Sandbox, line: str, text: str) -> None:
    sandbox.write(READ, accept=False)
    (sandbox.work / "config.toml").write_text(f'[workflow]\nname = "w"\n[connections.a]\nbase_url = "https://a.example"\npaths = ["/x"]\n{line}\n')
    assert text in sandbox.cli("check", str(sandbox.workflow)).err


def test_each_text_file_has_an_encoding() -> None:
    """Without encoding=, a computer with a different locale cannot read what unop wrote."""
    root, wrong = Path(__file__).parents[2], []
    files = [*root.glob("core/unop/**/*.py"), *root.glob("plugins/*/unop_*/**/*.py")]
    for file in files:
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or any(word.arg in ("encoding", None) for word in node.keywords):
                continue
            name = node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id if isinstance(node.func, ast.Name) else ""
            word = {item.arg: item.value for item in node.keywords}
            text = any(isinstance(word.get(key), ast.Constant) and word[key].value is True for key in ("text", "universal_newlines"))  # type: ignore[attr-defined]
            mode = word.get("mode") or (node.args[1] if len(node.args) > 1 else None)
            opened = isinstance(node.func, ast.Name) and name == "open" and not (isinstance(mode, ast.Constant) and "b" in str(mode.value))
            if name == "read_text" and not node.args or name == "write_text" and len(node.args) < 2 or text or opened:
                wrong.append(f"{file.relative_to(root)}:{node.lineno}")
    assert len(files) > 100 and wrong == []


def test_an_answer_cannot_control_the_terminal(sandbox: Sandbox) -> None:
    sandbox.write('@wf.step("work")\nasync def work(ctx):\n    return "one\\n\\ttwo\\x1b[2J\\x1b]0;x\\x07\\u202e\\rthree"\n')
    done = sandbox.cli("run", str(sandbox.workflow))
    assert done.code == 0 and "one\n\ttwo\\x1b[2J\\x1b]0;x\\x07\\u202e\\rthree" in done.out and "\x1b" not in done.out + done.err
    sandbox.write('@wf.step("work")\nasync def work(ctx):\n    raise ValueError("bad \\x1b[2J")\n')
    done = sandbox.cli("run", str(sandbox.workflow))
    assert done.code == 1 and "bad \\x1b[2J" in done.out and "\x1b" not in done.out + done.err


def test_a_resume_of_a_failed_run_names_the_fork(sandbox: Sandbox) -> None:
    sandbox.write('@wf.step("first")\nasync def first(ctx):\n    return 1\n\n@wf.step("work")\nasync def work(ctx):\n    if not ctx.vars.get("ok"):\n        raise ValueError("no")\n    return 2\n')
    assert sandbox.run().code == 1
    run = sandbox.run_id()
    done = sandbox.cli("resume", run)
    assert done.code == 1 and f"unop replay {run} --mode fork --from work" in done.err
    assert sandbox.cli("replay", run, "--mode", "fork", "--from", "work").code == 1  # the command is valid, and the cause is still there


def test_docs_of_rag_and_a_topic_that_is_almost_right(sandbox: Sandbox) -> None:
    assert "record_undo" in sandbox.cli("docs", "rag").out
    done = sandbox.cli("docs", "polcy")
    names = done.err.partition("Available: ")[2].strip().split(", ")
    assert done.code == 1 and "Did you mean policy" in done.err and names == sorted(names) and "rag" in names
    assert "Did you mean" not in sandbox.cli("docs", "zzzzzz").err


def test_a_setting_that_python_cannot_make_is_no_crash_of_the_plan(sandbox: Sandbox) -> None:
    sandbox.write(READ.replace('@wf.step("work")', '@wf.step("work", key={[]: 1})'), accept=False)
    done = sandbox.cli("check", str(sandbox.workflow))
    assert "Traceback" not in done.err and "work" in done.out
