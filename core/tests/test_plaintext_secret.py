"""A secret goes over https, or over http to this computer. Only the operator can permit more."""

import socket
from typing import Any

import pytest
from support import SECRET, Sandbox
from test_http_ssrf_redaction import send
from unop.contracts import BlockedRequest
from unop.defaults.http import HttpDriver

WORK = '@wf.step("work")\nasync def work(ctx):\n    return (await ctx.request("api", "GET", "/v1/x")).status\n'


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    found: list[Any] = []

    def refuse(address: Any, *args: Any, **kwargs: Any) -> Any:
        found.append(address[0])
        raise ConnectionRefusedError

    monkeypatch.setattr(socket, "create_connection", refuse)
    return found


@pytest.mark.parametrize("address, private", [("93.184.215.14", False), ("10.0.0.5", True)])
def test_a_secret_does_not_go_over_http_to_a_different_computer(opened: list[Any], address: str, private: bool) -> None:
    def driver(**options: Any) -> HttpDriver:
        return HttpDriver(resolver=lambda host, port: [address], allow_private_network=private, **options)

    for options in ({}, {"secret_header": "X-Api-Key"}):
        with pytest.raises(BlockedRequest, match="allow_insecure_http") as error:
            send(driver(**options), "http://api.example.test/v1", secret=SECRET)
        assert SECRET not in str(error.value)
    assert opened == []
    send(driver(), "http://api.example.test/v1")  # no secret
    send(driver(), "https://api.example.test/v1", secret=SECRET)
    send(driver(allow_insecure_http=True), "http://api.example.test/v1", secret=SECRET)
    assert opened == [address] * 3


@pytest.mark.parametrize("address", ["127.0.0.1", "::1"])
def test_http_to_this_computer_is_permitted(opened: list[Any], address: str) -> None:
    send(HttpDriver(resolver=lambda host, port: [address], allow_private_network=True), "http://localhost/v1", secret=SECRET)
    assert opened == [address]


def test_the_name_localhost_is_not_a_proof(opened: list[Any]) -> None:
    with pytest.raises(BlockedRequest, match="https"):
        send(HttpDriver(resolver=lambda host, port: ["93.184.215.14"]), "http://localhost/v1", secret=SECRET)
    assert opened == []


def test_only_the_operator_can_permit_it(sandbox: Sandbox) -> None:
    sandbox.api.url = "http://192.0.2.1:9"  # a documentation address: no computer has it
    sandbox.allow()
    sandbox.write(WORK)
    assert "allow_insecure_http" in sandbox.cli("check", "workflow.py").out
    result = sandbox.run()
    assert result.code == 1 and "a secret needs an https address" in result.json["error"], result
    sandbox.policy.write_text(sandbox.policy.read_text() + "allow_insecure_http = true\n")
    assert "allow_insecure_http" not in sandbox.cli("check", "workflow.py").out
    sandbox.allow()
    sandbox.write(WORK, extra="# allow_insecure_http = true\n", accept=False)
    result = sandbox.cli("check", "workflow.py")
    assert result.code == 1 and "allow_insecure_http" in result.out + result.err
