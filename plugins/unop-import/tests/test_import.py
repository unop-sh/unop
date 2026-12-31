"""Each format: detect, convert, 'unop check', and a dry run with the fixtures that unop-import wrote."""

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import tomllib
import zipfile
from collections.abc import Sequence
from pathlib import Path

import pytest
from unop import manifest, policy

from unop_import import ImportProblem, convert, detect, files
from unop_import.cli import main
from unop_import.importers import FORMATS, load

SOURCES = {path.stem: path for path in sorted((Path(__file__).parent / "sources").iterdir())}
SECRETS = {"TOKEN": "tok-9f8E7d6C5b4A3z2Y1x0W", "KEY": "k3y_Zz81QmVt55LpRw07", "PASSWORD": "Hunter2-Hunter2", "SLACK": "xo" + "xb-1111111111-2222222222-abcdefABCDEF", "BASIC": "b3BzOkh1bnRlcjItSHVudGVyMg=="}


def source(name: str) -> bytes:
    text = SOURCES[name].read_text(encoding="utf-8")
    for mark, value in SECRETS.items():
        text = text.replace(f"@@{mark}@@", value)
    assert "@@" not in text
    return text.encode()


def start(folder: Path, *words: str) -> subprocess.CompletedProcess[str]:
    env = {"PATH": os.environ["PATH"], "HOME": str(folder.parent)}
    return subprocess.run([sys.executable, "-m", "unop.cli", *words], cwd=folder, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)


def prove(folder: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """unop check has no problem, and the dry run ends well. The test is the person who accepts the workflow."""
    done = start(folder, "check", "workflow.py")
    assert done.returncode == 0 and "Problems" not in done.stdout and "UNKNOWN" not in done.stdout, done.stdout + done.stderr
    monkeypatch.setenv("HOME", str(folder.parent))
    loaded = manifest.load(folder / "workflow.py")
    policy.accept(policy.Acceptance(loaded.workflow_path, loaded.manifest_digest, loaded.code_digest))
    done = start(folder, "run", "workflow.py", "--dry-run", "--fixtures", "fixtures.json", "--json")
    assert done.returncode == 0, done.stdout + done.stderr
    result: dict[str, object] = json.loads(done.stdout.strip().splitlines()[-1])
    assert result["state"] == "SUCCEEDED", done.stderr
    return result


def test_each_format_has_a_source() -> None:
    assert set(SOURCES) == set(FORMATS) and len(FORMATS) == 12


@pytest.mark.parametrize("name", SOURCES)
def test_each_format(name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    file = tmp_path / SOURCES[name].name
    file.write_bytes(source(name))
    assert detect(load(file.read_bytes(), file.name)[0]) == name
    out = tmp_path / "new"
    assert main([str(file), "--out", str(out)]) == 0
    assert f"({name})" in capsys.readouterr().out
    ast.parse((out / "workflow.py").read_text(encoding="utf-8"))
    prove(out, monkeypatch)
    for path in out.rglob("*"):  # no secret, also not in another form
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            assert not [mark for mark, value in SECRETS.items() if value in text], path
    report = (out / "MIGRATION_REPORT.md").read_text(encoding="utf-8")
    assert "Manual Review Required" in report and "| Item | Field | Now |" in report
    [(flow, _)] = convert(source(name), file.name, "auto")
    assert all(node.label and node.detail for node in flow.nodes) and len(re.findall(r"^\| .* \| (?:converted|in a different step|trigger|comment|\*\*manual review\*\*) \| .* \|$", report, re.M)) == len(flow.nodes)


# The other direction

@pytest.mark.parametrize("to", ["aws-step-functions", "n8n", "github-actions"])
@pytest.mark.parametrize("name", SOURCES)
def test_there_and_back(name: str, to: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    file = tmp_path / SOURCES[name].name
    file.write_bytes(source(name))
    assert main([str(file), "--out", str(tmp_path / "one")]) == 0
    out = tmp_path / ("two.yml" if to == "github-actions" else "two.json")
    capsys.readouterr()
    assert main(["export", str(tmp_path / "one/workflow.py"), "--to", {"aws-step-functions": "asl"}.get(to, to), "--out", str(out)]) == 0, capsys.readouterr().err
    left_open = re.findall(r"^  (\w+): ", capsys.readouterr().out, re.M)
    assert detect(load(out.read_bytes(), out.name)[0]) == to
    assert main([str(out), "--out", str(tmp_path / "three")]) == 0
    one, three = calls(prove(tmp_path / "one", monkeypatch), left_open), calls(prove(tmp_path / "three", monkeypatch))
    if to != "github-actions":  # there, a request is a script with curl
        assert three == one


def calls(result: dict[str, object], but: Sequence[str] = ()) -> list[str]:
    """The HTTP requests of a dry run that unop-import converted."""
    trace: object = result["trace"]
    assert isinstance(trace, list)
    return sorted(row["detail"] for row in trace if re.match(r"[A-Z]+ https://(?!not-converted)", row["detail"]) and row["step"] not in but)


BY_HAND = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "by-hand"
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.step("read")
async def read(ctx: StepContext) -> dict:
    ticket = await ctx.request("desk", "GET", f"/tickets/{ctx.vars['event']['id']}")
    owner = await ctx.request("desk", "GET", "/users/" + ticket.body["owner"])
    return {"title": ticket.body["title"], "mail": owner.body["mail"], "level": ticket.body["level"]}


@wf.step("close")
async def close(ctx: StepContext) -> None:
    await ctx.request("desk", "POST", "/close", json={"text": f"{ctx.output('read')['title']} for {ctx.output('read')['mail']}"}, irreversible=True)


@wf.step("count")
async def count(ctx: StepContext) -> int:
    return sum(1 for _ in ctx.output("read"))
'''


def by_hand(folder: Path) -> Path:
    folder.mkdir()
    (folder / "workflow.py").write_text(BY_HAND)
    (folder / "config.toml").write_text('[workflow]\nname = "by-hand"\n[connections.desk]\nbase_url = "https://desk.example.com"\nmethods = ["GET", "POST"]\npaths = ["/*"]\nsecret_ref = "env://DESK"\n'
                                        '[[routes]]\nfrom = "read"\nfield = "level"\ngt = 3\nto = "close"\n[[routes]]\nfrom = "read"\nto = "count"\n')
    return folder / "workflow.py"


def test_a_workflow_that_a_person_wrote(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Two requests in one step, names of variables, and a route on a value. A step of real Python stays open."""
    workflow = by_hand(tmp_path / "a")
    assert main(["export", str(workflow), "--to", "asl", "--out", str(tmp_path / "a.json")]) == 0
    assert "1 parts" in capsys.readouterr().out
    states = json.loads((tmp_path / "a.json").read_text())["States"]
    assert list(states) == ["read_1", "read", "read_route", "close", "count"]
    assert states["read"]["Parameters"]["ApiEndpoint.$"] == "States.Format('https://desk.example.com/users/{}', $.steps.read_1.ResponseBody.owner)"
    assert states["read_route"]["Choices"] == [{"Variable": "$.steps.read_1.ResponseBody.level", "NumericGreaterThan": 3, "Next": "close"}] and states["read_route"]["Default"] == "count"
    assert states["close"]["Parameters"]["RequestBody"] == {"text.$": "States.Format('{} for {}', $.steps.read_1.ResponseBody.title, $.steps.read.ResponseBody.mail)"}
    assert "WRITE_THIS_STEP" in states["count"]["Resource"]


def test_the_name_of_a_header_is_not_code(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """'unop check' refuses this name. The export must refuse it too, and the script quotes each name."""
    from unop_import.export import _shell

    workflow = by_hand(tmp_path / "a")
    config = tmp_path / "a/config.toml"
    good = config.read_text()
    config.write_text(good.replace('secret_ref = "env://DESK"', 'secret_ref = "env://DESK"\nsecret_header = "X-Key"'))
    assert main(["export", str(workflow), "--to", "github-actions", "--out", str(tmp_path / "a.yml")]) == 0
    assert _shell("X-Key: ") + '"$SECRET"' in (tmp_path / "a.yml").read_text()
    config.write_text(good.replace('secret_ref = "env://DESK"', 'secret_ref = "env://DESK"\nsecret_header = "X: y\\"; touch pwned #"'))
    capsys.readouterr()
    assert main(["export", str(workflow), "--to", "github-actions", "--out", str(tmp_path / "b.yml")]) == 1
    assert "secret_header" in capsys.readouterr().err and not (tmp_path / "b.yml").exists()


def test_only_the_key_on_loses_its_quotes(tmp_path: Path) -> None:
    workflow = by_hand(tmp_path / "a")
    workflow.write_text(BY_HAND.replace('sum(1 for _ in ctx.output("read"))', """len("'on': x")"""))
    assert main(["export", str(workflow), "--to", "github-actions", "--out", str(tmp_path / "a.yml")]) == 0
    text = (tmp_path / "a.yml").read_text()
    assert "\non:\n" in text and "'on': x" in text  # the second one is a part of a script


def test_a_pass_state_gives_its_input(tmp_path: Path) -> None:
    task = {"Type": "Task", "Resource": "arn:aws:states:::http:invoke", "Parameters": {"Method": "GET", "ApiEndpoint": "https://a.example.com/a"}, "ResultPath": "$.one", "Next": "Wait here"}
    last = {**task, "Parameters": {"Method": "GET", "ApiEndpoint.$": "States.Format('https://a.example.com/{}/{}', $.one.ResponseBody.id, $.copy.one.ResponseBody.id)"}, "End": True}
    del last["Next"]
    states = {"One": task, "Wait here": {"Type": "Pass", "Next": "Copy"}, "Copy": {"Type": "Pass", "ResultPath": "$.copy", "Next": "Last"}, "Last": last}
    (tmp_path / "a.json").write_text(json.dumps({"StartAt": "One", "States": states}))
    assert main([str(tmp_path / "a.json"), "--out", str(tmp_path / "new")]) == 0
    code = (tmp_path / "new/workflow.py").read_text()
    assert code.count('value(ctx, "one", "id")') == 2 and "gap_" not in code


def test_the_webhook_of_n8n(tmp_path: Path) -> None:
    assert main(["export", str(by_hand(tmp_path / "a")), "--to", "n8n", "--out", str(tmp_path / "a.json")]) == 0
    trigger, *nodes = json.loads((tmp_path / "a.json").read_text())["nodes"]
    assert all(node["executeOnce"] for node in nodes if node["type"].endswith(("httpRequest", "switch")))  # n8n starts a node one time for each item
    assert trigger["parameters"]["path"] == "by-hand" and len(trigger["webhookId"]) == 36  # without it, n8n uses a different address


def test_an_export_never_starts_the_code(tmp_path: Path) -> None:
    workflow = by_hand(tmp_path / "a")
    workflow.write_text(BY_HAND + f"\nopen({str(tmp_path / 'ran')!r}, 'w').close()\n")
    for to in ("asl", "n8n", "github-actions", "bundle"):
        assert main(["export", str(workflow), "--to", to, "--out", str(tmp_path / to)]) == 0
        assert main(["export", str(workflow), "--to", to, "--out", str(tmp_path / to)]) == 1  # it never replaces a file
    assert not (tmp_path / "ran").exists()


def test_the_bundle(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    file = tmp_path / "n8n.json"
    file.write_bytes(source("n8n"))
    assert main([str(file), "--out", str(tmp_path / "one")]) == 0
    for name in ("a.zip", "b.zip"):
        assert main(["export", str(tmp_path / "one/workflow.py"), "--to", "bundle", "--out", str(tmp_path / name)]) == 0
    assert (tmp_path / "a.zip").read_bytes() == (tmp_path / "b.zip").read_bytes()
    assert main([str(tmp_path / "a.zip"), "--out", str(tmp_path / "two")]) == 0
    assert {path.relative_to(tmp_path / "two"): path.read_bytes() for path in (tmp_path / "two").rglob("*") if path.is_file()} == \
        {path.relative_to(tmp_path / "one"): path.read_bytes() for path in (tmp_path / "one").rglob("*") if path.is_file()}
    prove(tmp_path / "two", monkeypatch)
    capsys.readouterr()

    def changed(name: str, change: dict[str, bytes]) -> Path:
        out = tmp_path / name
        with zipfile.ZipFile(tmp_path / "a.zip") as old, zipfile.ZipFile(out, "w") as new:
            for entry in {*old.namelist(), *change}:
                new.writestr(entry, change[entry] if entry in change else old.read(entry))
        return out

    assert main([str(changed("bad.zip", {"workflow.py": b"import os\n"})), "--out", str(tmp_path / "three")]) == 1 and "damaged" in capsys.readouterr().err
    from unop_import import bundle

    with zipfile.ZipFile(tmp_path / "a.zip") as archive:
        index = json.loads(archive.read("bundle.json"))
    index["files"]["../out.py"] = hashlib.sha256(b"x").hexdigest()
    index["digest"] = bundle._digest(index)
    assert main([str(changed("way.zip", {"../out.py": b"x", "bundle.json": json.dumps(index).encode()})), "--out", str(tmp_path / "three")]) == 1 and "outside" in capsys.readouterr().err
    assert not (tmp_path / "out.py").exists() and not (tmp_path / "three").exists()


def test_a_bundle_has_no_secret(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workflow = by_hand(tmp_path / "a")
    (workflow.parent / "README.md").write_text(f"Use {SECRETS['SLACK']}\n")
    assert main(["export", str(workflow), "--to", "bundle", "--out", str(tmp_path / "a.zip")]) == 1
    error = capsys.readouterr().err
    assert "looks like a secret" in error and SECRETS["SLACK"] not in error


# Files of somebody else

@pytest.mark.parametrize("path", ["../out.toml", "/tmp/out.toml", "a/../../out.toml", "..\\out.toml", "C:\\out.toml", "config.txt"])
def test_the_pack_stays_in_the_folder(path: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    file = tmp_path / "n8n.json"
    file.write_bytes(source("n8n"))
    assert main([str(file), "--out", str(tmp_path / "a/b"), "--pack-out", path]) == 1 and "below the output folder" in capsys.readouterr().err
    assert not (tmp_path / "a").exists()


def test_a_link_in_the_folder(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    file = tmp_path / "n8n.json"
    file.write_bytes(source("n8n"))
    (tmp_path / "new").mkdir()
    (tmp_path / "other").mkdir()
    (tmp_path / "new/packs").symlink_to(tmp_path / "other")
    assert main([str(file), "--out", str(tmp_path / "new")]) == 1 and "outside" in capsys.readouterr().err
    assert not list((tmp_path / "other").iterdir()) and len(list((tmp_path / "new").iterdir())) == 1


def test_a_file_that_exists_does_not_change(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    file = tmp_path / "n8n.json"
    file.write_bytes(source("n8n"))
    (tmp_path / "config.toml").write_text("mine")
    assert main([str(file), "--out", str(tmp_path)]) == 1 and "exists" in capsys.readouterr().err
    assert (tmp_path / "config.toml").read_text() == "mine" and not (tmp_path / "workflow.py").exists()


@pytest.mark.parametrize("text", ["!!python/object/apply:os.system ['touch ran']", "a: &a [x, x]\nb: &b [" + "*a, " * 20000 + "]", "a: [", "\x00\x01", "[]", "{}", "a: 1", "null", '"text"', "jobs: 3\non: push"])
def test_a_bad_file(text: str, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "x.yml").write_text(text)
    assert main(["x.yml", "--out", "new"]) == 1
    assert capsys.readouterr().err.startswith("unop-import: ") and [path.name for path in tmp_path.iterdir()] == ["x.yml"]


def test_aliases_cannot_make_a_small_file_large() -> None:
    for item in ("*a{}", "k: *a{}"):
        tag = "!!pairs " if ":" in item else ""
        bomb = "a0: &a0 [x]\n" + "".join(f"a{n}: &a{n} {tag}[{', '.join([item.format(n - 1)] * 9)}]\n" for n in range(1, 12))
        with pytest.raises(ImportProblem, match="aliases"):
            load(bomb.encode(), "x.yml")
    merge = "a0: &a0 {k: 1}\n" + "".join(f"a{n}: &a{n} {{<<: [{', '.join([f'*a{n - 1}'] * 9)}], x{n}: 1}}\n" for n in range(1, 12))
    assert len(load(merge.encode(), "x.yml")[0]["a11"]) == 12
    [shared] = load(("base: &base {image: x, env: {A: '1'}}\n" + "".join(f"job{n}: {{<<: *base, stage: test}}\n" for n in range(150))).encode(), "x.yml")
    assert shared["job149"] == {"image": "x", "env": {"A": "1"}, "stage": "test"}


NASTY = ['"""', "'; import os; os.system('x') #", "\\", "{ctx}", "{{", "#", "\n\n", "end", "import", "wf", "123", "🚨", "é ü ß", "  ", "a" * 400, "\u202ecod", "*/ --> ]]>", "value", "{'a': 1}", "%s %(x)s", "\x7f", "${{ x }}"]


def test_names_that_are_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The names, the texts, and the types of a source are only data."""
    nodes = [{"name": "Start", "type": "n8n-nodes-base.webhook", "parameters": {"path": '"""\nx = 1'}}]
    nodes += [{"name": name + str(number), "type": f"custom.{name}", "parameters": {"code": name, name: name}} if number % 3 == 0 else
              {"name": name + str(number), "type": "n8n-nodes-base.set", "typeVersion": 3.4, "parameters": {"assignments": {"assignments": [{"name": name or "x", "value": name, "type": "string"}]}, "options": {"dotNotation": False}}} if number % 3 == 1 else
              {"name": name + str(number), "type": "n8n-nodes-base.httpRequest", "typeVersion": 4.2, "parameters": {"url": f"https://a.example.com/{name}", "method": "POST", "sendBody": True, "bodyParameters": {"parameters": [{"name": name, "value": name}]}}}
              for number, name in enumerate(NASTY)]
    links = {str(one["name"]): {"main": [[{"node": two["name"], "type": "main", "index": 0}]]} for one, two in zip(nodes, nodes[1:])}
    file = tmp_path / "x.json"
    file.write_text(json.dumps({"name": '"""] evil\n[tool]', "nodes": nodes, "connections": links}))
    assert main([str(file), "--out", str(tmp_path / "new")]) == 0
    tree = ast.parse((tmp_path / "new/workflow.py").read_text())
    assert {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names} <= {"contextlib", "json", "re"}
    assert sum(isinstance(node, ast.AsyncFunctionDef) and node.name.startswith("undo_") is False for node in tree.body) == len(NASTY)
    tomllib.loads((tmp_path / "new/config.toml").read_text())
    prove(tmp_path / "new", monkeypatch)


def test_an_undo_path_is_not_code(tmp_path: Path) -> None:
    evil = 'x"); __import__("os").system("id"); ("{ctx}<number>'
    node = {"name": "Issue", "type": "n8n-nodes-base.github", "parameters": {"resource": "issue", "operation": "create", "owner": "a", "repository": evil, "title": evil, "body": evil}}
    file = tmp_path / "x.json"
    file.write_text(json.dumps({"name": "x", "nodes": [node], "connections": {}}))
    assert main([str(file), "--out", str(tmp_path / "new")]) == 0
    code = (tmp_path / "new/workflow.py").read_text()
    names = {node.id for node in ast.walk(ast.parse(code)) if isinstance(node, ast.Name)}
    assert "undo_issue" in code and "__import__" not in names


# Secrets

def test_the_scrubber() -> None:
    from unop_import.scrub import Scrubber

    secret = "aB3dE5fG7hI9jK1lM3nO5pQ7"
    for text, field in ((f"Bearer {secret}", "x"), (f"https://user:{secret}@host/x", "url"), (f"curl -H 'Authorization: token {secret}' https://x", "run"), (f"PASSWORD={secret} make", "run"), (f"mysql -p{secret} -h db", "run"),
                        (f'{{"api_key": "{secret}"}}', "body"), (secret, "apiKey"), (secret, "DB_PASSWORD"), (f"const k = '{secret}{secret}'", "code"), (f"-----BEGIN RSA PRIVATE KEY-----\n{secret}\n-----END RSA PRIVATE KEY-----", "x"),
                        (f"https://hooks.slack.com/services/T000/B000/{secret}", "url"), (f"https://x.example.com/a?token={secret}&b=1", "url"), (f"sshpass -p {secret} ssh host", "run")):
        scrub = Scrubber()
        assert secret not in scrub.text(text, "a", field), text
        assert scrub.fields and secret not in repr(scrub.fields)
    scrub = Scrubber()
    once = scrub.text(f"https://x.example.com/a?api_key={secret}&b=1", "a", "url")
    assert scrub.seal(scrub.text(once, "a", "url")) == once and list(scrub.found) == [secret]
    for text, field in (("{{ $json.token }}", "password"), ("${API_KEY}", "token"), ("the token of the day", "text"), ("3f2504e0-4f89-11d3-9a0c-0305e82c3301", "id"), ("https://a.example.com/a/b", "url"), ("order 12345678", "text")):
        assert Scrubber().text(text, "a", field) == text


@pytest.mark.parametrize("text", ["a" * 60_000, "a." * 30_000, "-" * 60_000, "hf-" * 20_000, "re_a-" * 12_000, "password" * 8_000, "pass." * 12_000 + "=", "code=" * 12_000, "eyJaaaaaaaa-" * 5_000, "hook." * 12_000, "aB3" * 20_000])
def test_the_scrubber_is_fast_for_a_long_word(text: str) -> None:
    """The time grows with the length, and not with its square: before, 16,000 letters took more than 20 seconds."""
    from unop_import.scrub import Scrubber

    start = time.perf_counter()
    Scrubber().text(text, "a", "code")
    assert time.perf_counter() - start < 5


def test_an_error_has_no_secret(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "x.json").write_text(f'{{"token": "{SECRETS["TOKEN"]}", ')
    assert main([str(tmp_path / "x.json"), "--out", str(tmp_path / "new")]) == 1
    assert SECRETS["TOKEN"] not in "".join(capsys.readouterr())


# Graphs

def flow(links: dict[str, list[list[str]]], kinds: dict[str, str] | None = None) -> bytes:
    names = list(dict.fromkeys([*links, *(name for rows in links.values() for row in rows for name in row)]))
    test = {"conditions": {"conditions": [{"leftValue": "={{ $('T').item.json.body.x }}", "rightValue": "1", "operator": {"type": "string", "operation": "equals"}}]}}
    nodes = [{"name": name, "type": "n8n-nodes-base." + ("webhook" if name[0] == "T" else "if" if name[0] == "I" else "httpRequest"), "typeVersion": 4,
              "parameters": {} if name[0] == "T" else test if name[0] == "I" else {"url": f"https://a.example.com/{name}"}} for name in names]
    return json.dumps({"name": "g", "nodes": nodes, "connections": {name: {"main": [[{"node": target, "type": "main", "index": 0} for target in row] for row in rows]} for name, rows in links.items()}}).encode()


@pytest.mark.parametrize(("links", "expected"), [
    ({"T": [["A"]], "A": [["B", "C"]], "B": [["D"]], "C": [["D"]]}, "ABCD"),
    ({"T": [["I"]], "I": [["A"], ["B"]], "A": [["C"]], "B": [["C"]]}, "AC"),
    ({"T": [["A", "B"]], "A": [["C"]]}, "ABC"),
    ({"T": [["I", "J"]], "I": [["A"], ["B"]], "J": [["B"]]}, "ABJ"),  # the branches mix: each step looks itself
    ({"T": [["I"]], "I": [["A"], ["B"]], "A": [["B", "C"]], "B": [["D"]], "C": [["D"]]}, "ABCD"),
    ({"T": [["A"]], "U": [["B"]], "A": [["C"]], "B": [["C"]], "Tb": [["B"]]}, "AC"),  # two triggers: [vars] begin selects the first one
    ({"T": [["A"]], "A": [["B"]], "B": [["A", "C"]]}, "ABC"),  # a loop: the way back is in the report
    ({"T": [["A"]], "A": [["B", "C", "D"]], "B": [["E"]], "C": [["E"]], "D": [["F"]], "E": [["F"]]}, "ABCDEF"),
])
def test_graphs(links: dict[str, list[list[str]]], expected: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    file = tmp_path / "g.json"
    file.write_bytes(flow(links))
    assert main([str(file), "--out", str(tmp_path / "new")]) == 0
    assert "".join(row.rpartition("/")[2][0] for row in calls(prove(tmp_path / "new", monkeypatch))) == expected


def test_defaults_and_the_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fields = {"a": "={{ $json.body.a || $json.body.b || 'none' }}", "b": "={{ $now }}", "c": "=Hi {{ ($json.body.name || 'you') }}", "d": "={{ $json.body.a && 1 || 2 }}"}
    nodes = [{"name": "T", "type": "n8n-nodes-base.webhook", "parameters": {}}, {"name": "Set", "type": "n8n-nodes-base.set", "typeVersion": 3.4, "parameters": {"assignments": {"assignments": [{"name": name, "value": value, "type": "string"} for name, value in fields.items()]}}}]
    file = tmp_path / "x.json"
    file.write_text(json.dumps({"name": "x", "nodes": nodes, "connections": {"T": {"main": [[{"node": "Set", "type": "main", "index": 0}]]}}}))
    assert main([str(file), "--out", str(tmp_path / "new")]) == 0
    code = (tmp_path / "new/workflow.py").read_text()
    assert 'either(lambda: value(ctx, "event", "body", "a")' not in code and 'either(lambda: value(ctx, "event", "a"), lambda: value(ctx, "event", "b"), lambda: "none")' in code and "gap_1" in code and "gap_2" not in code
    config = tmp_path / "new/config.toml"
    config.write_text(re.sub(r"(?m)^event = .*$", 'event = { b = "two" }', config.read_text()))
    steps: object = prove(tmp_path / "new", monkeypatch)["steps"]
    assert isinstance(steps, list)
    output = steps[0]["output"]
    assert output["a"] == "two" and output["c"] == "Hi you" and re.match(r"20\d\d-\d\d-\d\dT", output["b"])
    for to in ("n8n", "github-actions", "asl"):
        assert main(["export", str(tmp_path / "new/workflow.py"), "--to", to, "--out", str(tmp_path / to)]) == 0


def test_presets(tmp_path: Path) -> None:
    file = tmp_path / "x.json"
    file.write_bytes(source("n8n"))
    assert main([str(file), "--out", str(tmp_path / "new")]) == 0
    pack = tomllib.loads((tmp_path / "new/packs/imported.toml").read_text())
    assert pack["packs"] == ["pack:slack"] and pack["connections"]["slack"]["use"] == "slack" and pack["connections"]["slack"]["secret_ref"] == "env://SLACK_TOKEN"
    assert "secret_ref" not in tomllib.loads((tmp_path / "new/config.toml").read_text()).get("connections", {}).get("not_converted", {})


def test_a_folder_of_files(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "in").mkdir()
    for name in SOURCES:
        (tmp_path / "in" / SOURCES[name].name).write_bytes(source(name))
    (tmp_path / "in/package.json").write_text('{"name": "x"}')
    assert main([str(tmp_path / "in"), "--out", str(tmp_path / "new")]) == 0
    out, error = capsys.readouterr()
    assert "12 workflows" in out and "1 files are not workflows" in out and "skipped package.json" in error and len(list((tmp_path / "new").iterdir())) == 12


def test_the_formats(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["formats"]) == 0
    out = capsys.readouterr().out
    assert all(name in out for name in (*FORMATS, "bundle", "asl"))


def test_the_public_functions() -> None:
    [(one, draft)] = convert(source("jira"), "jira.json", "jira")
    content = files(one, draft.scrub)
    assert content == files(one, draft.scrub) and set(content) >= {"workflow.py", "config.toml", "fixtures.json", "MIGRATION_REPORT.md", "packs/imported.toml"}
    with pytest.raises(ImportProblem):
        convert(source("jira"), "jira.json", "n8n")


# Data of the source and code

def n8n(*nodes: tuple[str, str, dict[str, object]]) -> bytes:
    """A webhook, and these nodes in one line."""
    rows = [{"name": name, "type": f"n8n-nodes-base.{kind}", "typeVersion": 4, **more} for name, kind, more in (("T", "webhook", {}), *nodes)]
    return json.dumps({"name": "g", "nodes": rows, "connections": {str(one["name"]): {"main": [[{"node": two["name"], "type": "main", "index": 0}]]} for one, two in zip(rows, rows[1:])}}).encode()


def fields(**values: str) -> dict[str, object]:
    return {"parameters": {"values": {"string": [{"name": name, "value": value} for name, value in values.items()]}}}


def converted(raw: bytes, file: str = "x.json") -> dict[str, str]:
    [(flow, draft)] = convert(raw, file)
    return files(flow, draft.scrub)


@pytest.mark.parametrize("secret", ["abcdef\\", 'abc"def\\', "return", "ctx.vars", "wf.step", "granted", "secret\nline"])
def test_a_secret_never_changes_the_code(secret: str) -> None:
    """The secret goes out of the data, and not out of the finished code. A backslash at its end removed the end of a text, and the next name was code."""
    found = converted(n8n(("Login", "set", fields(password=secret)), ("Fields", "set", fields(**{"note": f"{secret}", "+str(open('PWNED','w'))+": "}#"}))))
    tree = ast.parse(found["workflow.py"])
    assert not [node for node in ast.walk(tree) if isinstance(node, ast.Call) and ast.unparse(node.func) == "open"]
    texts = [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)]
    assert "+str(open('PWNED','w'))+" in texts and secret not in texts and "[REMOVED]" in texts
    tomllib.loads(found["config.toml"])


def test_a_secret_that_a_later_item_shows() -> None:
    found = converted(n8n(("Ask", "httpRequest", {"parameters": {"url": "https://a.example.com/v1/Zq81-kfow/x"}}), ("Login", "set", fields(password="Zq81-kfow"))))
    assert not [name for name, content in found.items() if "Zq81-kfow" in content]


def ask_n8n(name: str, credential: dict[str, str] | None = None, **headers: str) -> tuple[str, str, dict[str, object]]:
    rows = [{"name": key.replace("_", "-"), "value": value} for key, value in headers.items()]
    return name, "httpRequest", {"parameters": {"url": f"https://api.example.com/{name}", "headerParameters": {"parameters": rows}}, **({"credentials": {"httpHeaderAuth": credential}} if credential else {})}


def test_each_login_has_its_own_connection() -> None:
    one, two = "Bearer aaaabbbbccccdddd1111", "Bearer eeeeffff000011112222"
    found = converted(n8n(ask_n8n("A", Authorization=one), ask_n8n("B", Authorization=two), ask_n8n("C"), ask_n8n("D", Authorization=one)))
    rows = tomllib.loads(found["packs/imported.toml"])["connections"]
    assert sorted((row.get("secret_ref"), tuple(row["paths"])) for row in rows.values() if "secret_ref" in row) == [("env://EXAMPLE_TOKEN", ("/A", "/D")), ("env://EXAMPLE_TOKEN_2", ("/B",))]
    assert [row["paths"] for row in rows.values() if "secret_ref" not in row] == [["/C"]]
    found = converted(n8n(ask_n8n("A", {"id": "1", "name": "Sales"}), ask_n8n("B", {"id": "2", "name": "Stock"})))
    assert len({row["secret_ref"] for row in tomllib.loads(found["packs/imported.toml"])["connections"].values()}) == 2


def test_the_report_names_a_login_that_is_lost() -> None:
    found = converted(n8n(ask_n8n("A", {"id": "1", "name": "Sales"}, X_Api_Key="eeeeffff00001111zz", Authorization="Bearer aaaabbbbccccdddd1111")))
    report = found["MIGRATION_REPORT.md"]
    assert "Dropped: the header X-Api-Key" in report and "Dropped: the credentials of this item" in report and "eeeeffff" not in "".join(found.values())
    assert [row["secret_ref"] for row in tomllib.loads(found["packs/imported.toml"])["connections"].values()] == ["env://EXAMPLE_TOKEN"]


def test_many_branches_need_little_time() -> None:
    count = 60
    links: dict[str, list[list[str]]] = {"T": [["A0", "B0"]]}
    for number in range(count):
        links |= {f"A{number}": [[f"M{number}"]], f"B{number}": [[f"M{number}"]], f"M{number}": [[f"A{number + 1}", f"B{number + 1}"]] if number < count - 1 else [["End"]]}
    raw = json.loads(flow(links))
    for node in raw["nodes"]:
        node |= {"type": "n8n-nodes-base.webhook"} if node["name"] == "T" else {"type": "n8n-nodes-base.set", **fields(x="={{ $json.body.x }}")} if node["name"] == "End" else {"type": "n8n-nodes-base.noOp", "parameters": {}}
    assert 'value(ctx, "event", "x")' in converted(json.dumps(raw).encode())["workflow.py"]


@pytest.mark.parametrize("value", ["{{inputs.parameters.a%d}}{{inputs.parameters.a%d}}", "{{inputs.parameters.a0}}%.0d%.0d"])
def test_parameters_that_use_each_other(value: str) -> None:
    rows = "".join(f"      - {{name: a{n}, value: '{value % (n + 1, n + 1)}'}}\n" for n in range(40)) + "      - {name: a40, value: x}\n"
    raw = ("apiVersion: argoproj.io/v1alpha1\nkind: Workflow\nmetadata: {name: x}\nspec:\n  entrypoint: m\n  templates:\n  - name: m\n    inputs:\n      parameters:\n" + rows
           + "    steps:\n    - - name: s\n        template: h\n        arguments: {parameters: [{name: q, value: '{{inputs.parameters.a0}}'}]}\n"
           + "  - name: h\n    inputs: {parameters: [{name: q}]}\n    http: {url: 'https://api.example.com/{{inputs.parameters.q}}'}\n")
    assert len(converted(raw.encode(), "x.yaml")["workflow.py"]) < 1_000_000
