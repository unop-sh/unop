"""A repeat of an UNKNOWN call without an answer says nothing about the first try: V01_CONTRACT.md, external idempotency key."""

import threading
from http.server import ThreadingHTTPServer

from support import Sandbox

STEP = '''
@wf.step("one", retries=3)
async def one(ctx):
    return (await create(ctx, "a")).body
'''


def test_a_refused_connection_does_not_prove_that_the_first_try_had_no_effect(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    sandbox.write(STEP)
    sandbox.api.script.append("lost")  # the server did the work, and the answer did not come
    sandbox.run()
    run = sandbox.run_id()
    assert sandbox.state(run) == "NEEDS_OPERATOR" and sandbox.api.applied == ["a"]
    old = sandbox.api.server
    sandbox.api.close()
    sandbox.cli("resume", run, "--json")  # no connection
    assert [call["state"] for call in sandbox.calls(run)] == ["UNKNOWN"] and sandbox.state(run) == "NEEDS_OPERATOR"

    sandbox.api.server = ThreadingHTTPServer(("127.0.0.1", old.server_port), old.RequestHandlerClass)  # the server is back
    threading.Thread(target=sandbox.api.server.serve_forever, daemon=True).start()
    assert sandbox.cli("resume", run, "--json").json["state"] == "SUCCEEDED"
    assert sandbox.api.applied == ["a"]  # the same key: no second effect
