import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from unop_otel import OtelSink, trace_id

WORKFLOW = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "note"
# [tool.unop.connections.api]
# base_url = "URL"
# methods = ["GET", "POST", "DELETE"]
# paths = ["/*"]
# ///
from unop import Workflow
wf = Workflow()

@wf.undo("drop")
async def drop(ctx, data): await ctx.request("api", "DELETE", "/note", irreversible=True)

@wf.step("read")
async def read(ctx) -> str:
    return str((await ctx.request("api", "GET", "/note?private=1")).status)

@wf.step("write")
async def write(ctx) -> str:
    return str((await ctx.request("api", "POST", "/note", undo="drop", json={"text": "hidden-body"})).status)
'''


def test_a_run_and_its_rollback_are_one_trace(tmp_path: Path) -> None:
    seen: list[Any] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None: ...

        def do_GET(self) -> None:
            data = self.rfile.read(int(self.headers["Content-Length"] or 0))
            if self.path == "/v1/traces":
                seen.append((self.headers["X-Key"], json.loads(data)))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        do_POST = do_DELETE = do_GET

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    home, work = tmp_path / "home", tmp_path / "work"
    (home / ".config/unop").mkdir(parents=True)
    work.mkdir()
    (home / ".config/unop/policy.toml").write_text(f'''events = ["otel"]
[plugins.otel]
endpoint = "{url}"
headers = {{ X-Key = "env://OTEL_KEY" }}
[connections.api]
base_url = "{url}"
methods = ["GET", "POST", "DELETE"]
paths = ["/*"]
allow_private_network = true
gates = {{ POST = "ask", DELETE = "allow" }}
''')
    (work / "note.py").write_text(WORKFLOW.replace("URL", url))

    def unop(*args: str, code: int = 0) -> Any:
        done = subprocess.run([sys.executable, "-m", "unop.cli", *args], cwd=work, env={"HOME": str(home), "PATH": os.environ["PATH"], "OTEL_KEY": "k-1"},
                              capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        assert done.returncode == code and "WARNING" not in done.stderr, done.stdout + done.stderr
        return done.stdout

    waiting = json.loads(unop("run", "note.py", "--json", code=75))
    assert seen == []
    unop("approve", waiting["approvals"][0]["approval_id"])
    unop("resume", waiting["run_id"], "--json")
    unop("rollback", waiting["run_id"])
    server.shutdown()
    server.server_close()
    assert [key for key, _ in seen] == ["k-1", "k-1"]
    first, second = ([*body["resourceSpans"][0]["scopeSpans"][0]["spans"]] for _, body in seen)
    names = {span["name"]: span for span in first}
    assert set(names) == {"run note", "step read", "step write", "GET api", "POST api"}
    assert {span["traceId"] for span in first + second} == {trace_id(waiting["run_id"])}
    root = names["run note"]
    assert "parentSpanId" not in root and names["step write"]["parentSpanId"] == root["spanId"]
    assert names["POST api"]["parentSpanId"] == names["step write"]["spanId"] and names["POST api"]["events"][0]["name"] == "WAITING_APPROVAL"
    assert any(event["name"] == "approval.GRANTED" for event in root["events"])
    assert "hidden-body" not in json.dumps(seen[0][1]) and "private=1" not in json.dumps(seen[0][1])
    assert second[0]["name"] == "rollback note" and second[0]["parentSpanId"] == root["spanId"]
    ids = [span["spanId"] for span in first + second]
    assert len(ids) == len(set(ids)) and all(int(span["endTimeUnixNano"]) >= int(span["startTimeUnixNano"]) for span in first + second)


def test_wrong_settings() -> None:
    for options, words in (({"endpoint": "ftp://a"}, "endpoint"), ({"headers": {"X": "env://ABSENT"}}, "ABSENT is not set"),
                           ({"endpoint": "http://collector.internal:4318", "headers": {"X": "env://ABSENT"}}, "allow_insecure_http"),
                           ({"endpoint": "http://collector.internal:4318", "headers": {"X": "env://ABSENT"}, "allow_insecure_http": True}, "not set")):
        with pytest.raises(ValueError, match=words):
            OtelSink(**options)  # type: ignore[arg-type]
