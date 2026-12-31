"""The tests with a cluster need UNOP_TEST_KUBECONFIG: the file for a test cluster. They use the namespace unop-test."""

import asyncio
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest
from unop.contracts import BlockedRequest, Request, Response
from unop_k8s import K8sDriver

DEPLOYMENT: dict[str, Any] = {
    "apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web", "namespace": "unop-test", "labels": {"app": "web"}},
    "spec": {"replicas": 0, "selector": {"matchLabels": {"app": "web"}}, "template": {
        "metadata": {"labels": {"app": "web"}}, "spec": {"containers": [{"name": "web", "image": "example.invalid/none"}]}}}}


def send(op: str, path: str, driver: K8sDriver | None = None, context: str = "default", timeout: float = 20, secret: str | None = None, **args: Any) -> Response:
    driver = driver or K8sDriver()
    return asyncio.run(driver.send(driver.canonicalize(Request("k", op, f"k8s://{context}/{path}", args)), secret, "key", timeout))


@pytest.fixture
def cluster() -> str:
    if "UNOP_TEST_KUBECONFIG" not in os.environ:
        pytest.skip("no test cluster")
    text = Path(os.environ["UNOP_TEST_KUBECONFIG"]).read_text()
    space = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "unop-test"}}
    assert send("APPLY", "_/namespace/unop-test", secret=text, manifest=space).effect == "applied"
    if send("GET", "unop-test/deployment/web", secret=text).effect == "applied":
        send("DELETE", "unop-test/deployment/web", secret=text)
    return text


def test_a_change_and_its_undo(cluster: str) -> None:
    def go(op: str, path: str = "unop-test/deployment/web", **args: Any) -> Any:
        return send(op, path, secret=cluster, **args)

    absent = go("GET")
    assert absent.effect == "none" and absent.status == 404
    made = go("APPLY", manifest=DEPLOYMENT)
    assert made.effect == "applied" and made.body["before"] is None and made.body["object"]["spec"]["replicas"] == 0
    changed = go("PATCH", patch={"metadata": {"labels": {"tier": "gold"}}})
    assert changed.body["object"]["metadata"]["labels"]["tier"] == "gold" and "tier" not in changed.body["before"]["metadata"]["labels"]
    scaled = go("SCALE", replicas=1)
    assert scaled.effect == "applied" and scaled.body["before"]["spec"]["replicas"] == 0 and go("GET").body["spec"]["replicas"] == 1
    assert go("RESTART").effect == "applied"
    assert [item["metadata"]["name"] for item in go("LIST", "unop-test/deployments", selector="app=web").body["items"]] == ["web"]
    gone = go("DELETE")
    assert gone.effect == "applied" and go("GET").status == 404
    back = go("APPLY", manifest=gone.body["before"])  # the undo
    assert back.effect == "applied" and back.body["object"]["spec"]["replicas"] == 1
    wrong = json.loads(json.dumps(DEPLOYMENT))
    wrong["spec"]["replicas"] = "many"
    assert go("APPLY", manifest=wrong).effect in ("none", "unknown") and go("GET").body["spec"]["replicas"] == 1
    assert go("SCALE", "unop-test/deployment/other", replicas=1).effect == "none"
    assert go("LIST", "_/nodes").body["items"]
    go("DELETE")


def test_a_wrong_server_changes_nothing(tmp_path: Path) -> None:
    config = json.dumps({"apiVersion": "v1", "kind": "Config", "contexts": [{"name": "default", "context": {"cluster": "c", "user": "u"}}],
                         "clusters": [{"name": "c", "cluster": {"server": "http://127.0.0.1:9"}}], "users": [{"name": "u", "user": {"token": "secret-token"}}]})
    program = tmp_path / "kubectl"
    program.write_text(f"#!{sys.executable}\nimport sys; sys.exit('The connection to the server was refused')\n")
    program.chmod(0o755)
    with pytest.raises(BlockedRequest, match="refused"):
        send("SCALE", "a/deployment/web", K8sDriver(program=str(program)), secret=config, replicas=1)


def fake(tmp_path: Path, script: str) -> K8sDriver:
    program = tmp_path / "kubectl"
    program.write_text(f"#!{sys.executable}\nimport json, os, sys, time\na = sys.argv[1:]\nopen({str(tmp_path / 'log')!r}, 'a').write(json.dumps(a) + '\\n')\n"
                       "if 'get' in a and '--ignore-not-found' in a: print(json.dumps({'kind': 'X', 'metadata': {'namespace': 'a'}})); sys.exit()\n" + script)
    program.chmod(0o755)
    return K8sDriver(program=str(program))


@pytest.mark.parametrize(("script", "effect"), [
    ("sys.exit('Error from server (Forbidden): no')", "none"), ("sys.exit('Error from server (Timeout): x')", "unknown"),
    ("sys.exit('error: unexpected EOF')", "unknown"), ("time.sleep(60)", "unknown"), ("print('{}')", "applied")])
def test_the_effect_of_an_error(tmp_path: Path, script: str, effect: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("unop_k8s.GRACE_S", 0.5)
    assert send("SCALE", "a/deployment/web", fake(tmp_path, script), timeout=1, replicas=2).effect == effect


def test_the_kubeconfig_is_a_private_file_for_one_command(tmp_path: Path) -> None:
    driver = fake(tmp_path, f"p = os.environ['KUBECONFIG']; open({str(tmp_path / 'seen')!r}, 'w').write(p + ' ' + oct(os.stat(p).st_mode)); print(open(p).read())")
    reply = send("LOGS", "a/pod/web-1", driver, secret="token: my-secret-value", tail=5)
    path, mode = (tmp_path / "seen").read_text().split()
    assert stat.S_IMODE(int(mode, 8)) == 0o600 and not Path(path).exists() and "my-secret-value" not in str(reply.body)
    [command] = map(json.loads, (tmp_path / "log").read_text().splitlines())
    assert command[-3:] == ["logs", "web-1", "--tail=5"] and "--namespace=a" in command and "--context=default" in command


@pytest.mark.parametrize(("op", "path", "args"), [
    ("EXEC", "a/pod/web", {}), ("GET", "a/pod", {}), ("GET", "a/pod/--all", {}), ("GET", "a/pod/web/x", {}), ("GET", "a/pod,secret/web", {}), ("GET", "A/pod/web", {}),
    ("GET", "a/secret/web", {}), ("LIST", "a/secrets", {}), ("LIST", "a/secrets.v1", {}), ("LIST", "a/all", {}), ("LIST", "_/pods", {}), ("GET", "a/node/n1", {}),
    ("GET", "--kubeconfig=x/pod/web", {}), ("LOGS", "a/deployment/web", {}), ("SCALE", "a/deployment/web", {}), ("SCALE", "a/deployment/web", {"replicas": True}),
    ("SCALE", "a/deployment/web", {"replicas": -1}), ("DELETE", "a/pod/web", {"force": True}), ("LIST", "a/pods", {"selector": "a;b"}),
    ("LOGS", "a/pod/web", {"tail": "5"}), ("LOGS", "a/pod/web", {"container": "-c"}), ("PATCH", "a/pod/web", {"patch": "x"}),
    ("APPLY", "a/deployment/web", {"manifest": DEPLOYMENT}), ("APPLY", "unop-test/deployment/other", {"manifest": DEPLOYMENT}),
    ("APPLY", "unop-test/pod/web", {"manifest": DEPLOYMENT}), ("APPLY", "a/list/web", {"manifest": {"kind": "List"}}), ("APPLY", "a/pod/web", {"manifest": []}),
    ("APPLY", "unop-test/deployment.other/web", {"manifest": DEPLOYMENT})])
def test_wrong_requests_are_refused(op: str, path: str, args: dict[str, Any]) -> None:
    with pytest.raises(BlockedRequest):
        K8sDriver().canonicalize(Request("k", op, f"k8s://prod/{path}", args))


def test_the_risk() -> None:
    assert [K8sDriver().classify(Request("k", op, "", {})) for op in ("GET", "LIST", "LOGS", "SCALE", "DELETE")] == ["read"] * 3 + ["mutate"] * 2


CLUSTER_ROLE = {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRole", "metadata": {"name": "x"}}
SERVER = '''#!{python}
import json, sys
a = sys.argv[1:]
open({log!r}, "a").write(json.dumps(a) + "\\n")
item = json.loads({item!r})
if "apply" in a: print(json.dumps(item))
elif "--ignore-not-found" in a: print("" if {absent} else json.dumps(item))
else: print(json.dumps({{"kind": "List", "items": [item]}} if len([w for w in a if w[0] != "-"]) == 3 else item))
'''


@pytest.mark.parametrize("absent", [False, True])
@pytest.mark.parametrize(("op", "path", "args"), [
    ("GET", "a/zone.example.com/x", {}), ("LIST", "a/zone", {}), ("DELETE", "a/zone/x", {}), ("PATCH", "a/zone/x", {"patch": {"a": 1}}),
    ("RESTART", "a/zone/x", {}), ("APPLY", "a/zone/x", {"manifest": {"apiVersion": "example.com/v1", "kind": "Zone", "metadata": {"name": "x"}}})])
@pytest.mark.parametrize("place", [None, "b"])
def test_a_rule_for_a_namespace_reaches_no_other_object(tmp_path: Path, op: str, path: str, args: dict[str, Any], absent: bool, place: str | None) -> None:
    """kubectl ignores the namespace for a kind of the cluster. The driver looks at the object of the server before a change."""
    if absent and op not in ("GET", "LIST", "APPLY"):
        pytest.skip("the server refuses a change of an absent object")
    program, log = tmp_path / "kubectl", tmp_path / "log"
    item = json.dumps({"kind": "Zone", "metadata": {"name": "x"} | ({"namespace": place} if place else {})})
    program.write_text(SERVER.format(python=sys.executable, log=str(log), item=item, absent=absent))
    program.chmod(0o755)
    with pytest.raises(BlockedRequest, match="not in a"):
        send(op, path, K8sDriver(program=str(program)), **args)
    for command in map(json.loads, log.read_text().splitlines()):
        assert "get" in command or "--dry-run=server" in command


@pytest.mark.parametrize("kind", ["ns", "no", "pv", "sc", "crd", "clusterrole", "clusterrolebindings", "namespaces.v1"])
def test_the_usual_kinds_of_the_cluster_need_no_server_for_the_refusal(kind: str) -> None:
    with pytest.raises(BlockedRequest, match="Use the namespace _"):
        K8sDriver().canonicalize(Request("k", "DELETE", f"k8s://prod/a/{kind}/x", {}))
    K8sDriver().canonicalize(Request("k", "DELETE", f"k8s://prod/_/{kind}/x", {}))
    K8sDriver().canonicalize(Request("k", "APPLY", "k8s://prod/_/clusterrole/x", {"manifest": CLUSTER_ROLE}))


def test_no_program_and_an_output_without_an_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(BlockedRequest, match="cannot start the program /no/kubectl"):
        send("GET", "a/pod/x", K8sDriver(program="/no/kubectl"))
    monkeypatch.setattr("unop_k8s.MAX_OUTPUT", 100_000)
    program = tmp_path / "kubectl"
    program.write_text("#!/bin/sh\nhead -c 50000000 /dev/zero\n")
    program.chmod(0o755)
    reply = send("GET", "a/pod/x", K8sDriver(program=str(program)))
    assert reply.effect == "none" and "more than 100000 bytes" in str(reply.body)
