"""Each workflow below examples/ passes 'unop check' and a dry run with its own fixtures, in a private HOME. A new example is found by a glob."""

import json
import re
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from support import SECRET, MockApi, Result, Sandbox

EXAMPLES = Path(__file__).parents[2] / "examples"
WORKFLOWS = sorted(path for path in EXAMPLES.rglob("*.py") if "# /// script" in path.read_text(encoding="utf-8")
                   and not any(part.startswith(".") for part in path.relative_to(EXAMPLES).parts))
FOLDERS = sorted(path for path in EXAMPLES.iterdir() if path.is_dir() and not path.name.startswith((".", "__")))


class Api(MockApi):
    """The servers of the examples and a policy server. The script and the memory of the keys are those of MockApi."""

    healthy = True

    def answer(self, method: str, path: str, key: str | None, auth: str, raw: bytes) -> tuple[int, dict[str, Any]] | None:
        if path == "/v1/data/unop/decision":
            return 200, {"result": "allow"}
        if method == "GET":
            super().answer(method, path, key, auth, raw)
            return 200, {"captured_cents": 9900, "refunded_cents": 0, "version": "1.4.0", "ok": self.healthy or path != "/health/web"}
        return super().answer(method, path, key, auth, json.dumps({"name": path.rsplit("/", 1)[1]}).encode())

    def keys(self, method: str, path: str) -> list[str | None]:
        return [hit.key for hit in self.hits if (hit.method, hit.path) == (method, path)]


@pytest.fixture
def api() -> Iterator[Api]:
    api = Api()
    yield api
    api.close()


@pytest.fixture
def box(tmp_path: Path, api: Api) -> Sandbox:
    return Sandbox(tmp_path, api)


def use(box: Sandbox, folder: str, *changes: tuple[str, str]) -> None:
    """Copy one workflow with other addresses, and accept it."""
    text = (EXAMPLES / folder / "workflow.py").read_text(encoding="utf-8")
    for old, new in changes:
        assert old in text
        text = text.replace(old, new)
    box.workflow.write_text(text, encoding="utf-8")
    box.accept()


def dry(box: Sandbox, *args: str) -> Result:
    return box.cli("run", str(box.workflow), "--dry-run", "--json", *args)


def block(folder: Path) -> str:
    """The operator policy in the README."""
    found = re.findall(r"```toml\n(# ~/\.config/unop/policy\.toml\n.*?)```", (folder / "README.md").read_text(encoding="utf-8"), re.S)
    assert len(found) == 1
    return str(found[0])


def requests(result: Result) -> dict[str, str]:
    return {f"{row['op']} {row['target']}": row["gate"] for row in result.json["requests"]}


def test_the_glob_finds_the_examples() -> None:
    assert {"01_hello_mock.py", "02_http_triage.py", "03_crash_rollback.py"} <= {path.name for path in WORKFLOWS}
    assert {"noc-incident-triage", "bounded-refund-approval", "parallel-release-check", "webhook-ops-digest"} <= {path.name for path in FOLDERS}


@pytest.mark.parametrize("folder", FOLDERS, ids=lambda path: path.name)
def test_a_folder_is_complete(folder: Path) -> None:
    for name in ("workflow.py", "fixtures.json", "README.md"):
        assert (folder / name).is_file(), f"{folder.name} has no {name}"
    here = f"examples/{folder.name}"
    readme = (folder / "README.md").read_text(encoding="utf-8")
    for command in (f"unop check {here}/workflow.py --accept\n", f"unop run {here}/workflow.py --dry-run --fixtures {here}/fixtures.json\n", f"unop run {here}/workflow.py"):
        assert f"\nuv run {command}" in readme


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: str(path.relative_to(EXAMPLES)))
def test_check_and_dry_run(box: Sandbox, path: Path) -> None:
    box.workflow = path  # the original file, thus also its paths in [tool.uv.sources]
    sources = tomllib.loads("".join(line[2:] for line in path.read_text(encoding="utf-8").split("# ///\n")[0].splitlines(keepends=True)[1:]))["tool"]["uv"]["sources"]
    assert all((path.parent / source["path"] / "pyproject.toml").is_file() for source in sources.values())
    check = box.cli("check", str(path), "--json")
    assert check.code == 0, check.out + check.err
    assert check.json["problems"] == []
    assert not {"deny", "unknown"} & {row["gate"] for row in check.json["requests"]}
    assert dry(box).code == 77  # not accepted yet
    box.accept()
    if path.name == "03_crash_rollback.py":  # it writes files, and a dry run refuses that. The next test runs it live
        return
    fixtures = path.with_name("fixtures.json")
    result = dry(box, *(["--fixtures", str(fixtures)] if fixtures.exists() else []))
    assert result.code == 0, result.out + result.err
    assert result.json["state"] == "SUCCEEDED"
    if fixtures.exists():
        assert "no fixture" not in result.out and "no call used the fixture" not in result.err
    assert not box.api.hits


def test_crash_rollback(box: Sandbox) -> None:
    """The dry run stops before it deletes a file outside its temporary directory. The live run writes and removes its two files."""
    box.workflow = EXAMPLES / "03_crash_rollback.py"
    box.accept()
    (box.work / "fixtures.json").write_text('{"tool create_file": [{"undo_data": "first.txt"}, {"undo_data": "second.txt"}]}')
    refused = dry(box, "--fixtures", "fixtures.json")
    assert refused.code == 1 and "dry run: the workflow code tried to change" in refused.json["error"]
    box.run()
    assert box.finish(box.run_id()) == "SUCCEEDED"
    assert box.rows("SELECT output FROM runs")[0]["output"] == '"files after the undo: []"'
    assert not list(box.work.glob("*.txt"))


@pytest.mark.parametrize("folder", FOLDERS, ids=lambda path: path.name)
def test_policy_of_the_readme(box: Sandbox, folder: Path) -> None:
    before = box.cli("check", str(folder / "workflow.py"), "--json")
    box.policy.write_text(block(folder), encoding="utf-8")
    after = box.cli("check", str(folder / "workflow.py"), "--json")
    assert after.code == 0, after.out + after.err
    assert [before.json[key] for key in ("requests", "plugins")] != [after.json[key] for key in ("requests", "plugins")]


def test_policy_effects(box: Sandbox) -> None:
    def gates(name: str) -> dict[str, str]:
        box.policy.write_text(block(EXAMPLES / name), encoding="utf-8")
        return requests(box.cli("check", str(EXAMPLES / name / "workflow.py"), "--json"))

    triage = gates("noc-incident-triage")
    assert triage["EXEC ssh://ops@bastion.example.com/ping -c 3 ....example.com"] == "allow"
    assert triage["POST https://balancer.example.com/v1/pools/web/drains"] == "ask"
    assert gates("parallel-release-check")["POST https://deploy.example.com/v1/releases"] == "allow"
    assert gates("webhook-ops-digest") == {"SEND smtps://smtp.example.com/ops@example.com": "allow"}
    refund = EXAMPLES / "bounded-refund-approval"
    assert gates(refund.name)["POST https://payments.example.com/v1/refunds"] == "ask"
    for text in (block(refund), all_of(block(refund))):
        box.policy.write_text(text, encoding="utf-8")
        plugins = box.cli("check", str(refund / "workflow.py"), "--json").json["plugins"]
        assert [(row["seam"], row["name"]) for row in plugins] == [("approval", "compose")]
        assert "codeword" in json.dumps(plugins[0]["settings"])


def all_of(policy: str) -> str:
    """The second gate in the README."""
    line = re.search(r"`(all = \[.*?\])`", (EXAMPLES / "bounded-refund-approval/README.md").read_text(encoding="utf-8"))
    assert line
    return re.sub(r"(?m)^quorum = .*$", line[1], policy)


@pytest.mark.parametrize("folder, fixture, body, problem", [
    ("noc-incident-triage", "GET https://alerts.example.com/v1/alerts/1001", {"host": "web-1; reboot"}, "ValidationError"),
    ("webhook-ops-digest", "agent write_digest", None, "ValidationError"),
])
def test_text_from_outside_is_data(box: Sandbox, folder: str, fixture: str, body: Any, problem: str) -> None:
    """A wrong host starts no command and sends no mail."""
    use(box, folder)
    fixtures = json.loads((EXAMPLES / folder / "fixtures.json").read_text(encoding="utf-8"))
    if body:
        fixtures[fixture] = {"body": body}
    (box.work / "fixtures.json").write_text(json.dumps(fixtures))
    (box.work / "vars.json").write_text(json.dumps({"event": {"alerts": [{"host": "../db-1", "severity": "high", "text": "x"}]}}))
    result = dry(box, "--fixtures", "fixtures.json", "--vars", "vars.json")
    assert (result.code, result.json["state"]) == (1, "FAILED")
    assert problem in result.json["error"]
    assert "EXEC ssh" not in result.out and "SEND smtps" not in result.out


def test_triage_puts_the_last_server_back(box: Sandbox) -> None:
    use(box, "noc-incident-triage")
    fixtures = json.loads((EXAMPLES / "noc-incident-triage/fixtures.json").read_text(encoding="utf-8"))
    fixtures["GET https://balancer.example.com/v1/pools/web"] = {"body": {"active": 0}}
    (box.work / "fixtures.json").write_text(json.dumps(fixtures))
    result = dry(box, "--fixtures", "fixtures.json")
    assert (result.code, result.json["state"]) == (1, "FAILED")
    assert "DELETE https://balancer.example.com/v1/pools/web/drains/drain-7" in result.out


@pytest.mark.parametrize("variables", [["amount_cents=50001"], ["amount_cents=0"], ["amount_cents=9901"], ["payment_id=pay_1/../2"]])
def test_refund_has_a_limit(box: Sandbox, variables: list[str]) -> None:
    use(box, "bounded-refund-approval")
    result = dry(box, "--fixtures", str(EXAMPLES / "bounded-refund-approval/fixtures.json"), *(f"--var={item}" for item in variables))
    assert (result.code, result.json["state"]) == (1, "FAILED")
    assert "POST" not in result.out


def test_refund_waits_for_two_methods_and_settles_one_time(box: Sandbox, api: Api) -> None:
    """The gate of the README with a mock policy server and real codewords. Without a terminal, the security key gives no answer."""
    use(box, "bounded-refund-approval", ("https://payments.example.com", api.url))
    box.policy.write_text(block(EXAMPLES / "bounded-refund-approval").replace("http://127.0.0.1:8181", api.url) + f"""
[connections.payments]
base_url = "{api.url}"
methods = ["GET", "POST"]
paths = ["/v1/payments/*", "/v1/refunds"]
secret_ref = "env://PAYMENTS_TOKEN"
allow_private_network = true
""", encoding="utf-8")
    box.env["PAYMENTS_TOKEN"] = SECRET

    def resume(with_word: bool) -> Result:
        box.env.pop("UNOP_CODEWORD", None)
        if with_word:
            box.env["UNOP_CODEWORD"] = box._run([sys.executable, "-m", "unop_codeword", "new"], check=True).out.strip()
        return box.cli("resume", run_id, "--json")

    first = box.run()
    assert (first.code, first.json["state"]) == (75, "WAITING_APPROVAL"), first.err
    run_id = first.json["run_id"]
    assert box.cli("approve", first.json["approvals"][0]["approval_id"]).code == 1  # not around the gate
    assert resume(with_word=False).code == 75  # one of three is not sufficient
    second = resume(with_word=True)  # grants the question of ctx.approve, not the request
    assert second.code == 75
    assert second.json["approvals"][0]["request"]["op"] == "POST"
    assert api.applied == []
    api.script.append("lost")  # the server settles, but its answer does not arrive
    assert resume(with_word=True).json["state"] == "NEEDS_OPERATOR"
    done = resume(with_word=False)
    assert (done.code, done.json["output"]) == (0, "refund refunds is settled"), done.err
    keys = api.keys("POST", "/v1/refunds")
    assert len(keys) == 2 and keys[0] and keys[0] == keys[1]
    assert api.applied == ["refunds"]
    actors = [str(row["actor"]) for row in box.rows("SELECT actor FROM approvals")]
    assert len(actors) == 2 and all("quorum 2/3: opa, codeword" in actor for actor in actors)


def test_a_bad_release_check_fails_the_run_and_rollback_removes_the_release(box: Sandbox, api: Api) -> None:
    use(box, "parallel-release-check", ("https://deploy.example.com", api.url), ("https://status.example.com", api.url))
    policy = block(EXAMPLES / "parallel-release-check")
    for old in ("https://deploy.example.com", "https://status.example.com"):
        policy = policy.replace(f'base_url = "{old}"', f'base_url = "{api.url}"\nallow_private_network = true')
    box.policy.write_text(policy, encoding="utf-8")
    box.env["DEPLOY_TOKEN"] = SECRET
    good = box.run()
    assert (good.code, set(good.json["output"])) == (0, {"check_api", "check_web", "check_worker"}), good.err
    api.healthy = False
    bad = box.cli("run", str(box.workflow), "--run-id", "release-1", "--json")
    assert (bad.code, bad.json["state"]) == (1, "FAILED")
    assert api.deleted == []  # a failed check does not remove the release by itself
    assert box.cli("rollback", "release-1", "--json").json["state"] == "ROLLED_BACK"
    assert api.deleted == ["releases"]
