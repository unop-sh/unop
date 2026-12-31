"""The harness must detect a fault before the kernel exists."""

import http.client
import json
import subprocess
import sys

import pytest
from support import KILLED, TESTS, Crash, MockApi


def post(api: MockApi, key: str) -> int:
    connection = http.client.HTTPConnection("127.0.0.1", api.server.server_port, timeout=5)
    connection.request("POST", "/v1/items", json.dumps({"name": "a"}), {"Idempotency-Key": key})
    return connection.getresponse().status


def test_mock_api_applies_a_key_once_and_a_new_key_again(api: MockApi) -> None:
    assert (post(api, "k1"), post(api, "k1")) == (200, 200)
    assert api.applied == ["a"]
    post(api, "k2")
    assert api.applied == ["a", "a"]


def test_mock_api_lost_applies_and_drop_does_not(api: MockApi) -> None:
    api.script.extend(["lost", "drop", "reject"])
    with pytest.raises(http.client.RemoteDisconnected):
        post(api, "k1")
    assert api.applied == ["a"]
    assert post(api, "k1") == 200
    with pytest.raises(http.client.RemoteDisconnected):
        post(api, "k2")
    assert post(api, "k2") == 400
    assert api.applied == ["a"]


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("matches", [True, False])
def test_crash_hook_kills_only_at_the_selected_transition(when: str, matches: bool) -> None:
    crash = Crash("set_call", None, "PLANNED", when)
    new = "PLANNED" if matches else "DENIED"
    code = ("import support\nfrom unop.journal import Journal\n"
            "Journal.set_call = lambda self, *a, **k: print('written', flush=True)\n"
            f"support.install_crash(support.Crash(*{tuple(crash)!r}))\n"
            f"Journal.set_call(None, 'c', 1, None, {new!r})")
    done = subprocess.run([sys.executable, "-c", code], cwd=TESTS, capture_output=True, text=True)
    assert done.returncode == (KILLED if matches else 0), done.stderr
    assert done.stdout == ("" if matches and when == "before" else "written\n")
