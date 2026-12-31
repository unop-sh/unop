# unop-otel

`events:otel` sends one OpenTelemetry trace for each run, to Jaeger, Tempo, Honeycomb, or an OpenTelemetry Collector. It uses the standard library
only, and OTLP over HTTP with JSON.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. `HOME=$PWD` keeps your own operator policy as it is. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-otel"

[connections.tickets]
base_url = "https://tickets.example.com"
methods = ["POST"]
paths = ["/notes"]
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.step("note")
async def note(ctx: StepContext) -> str:
    reply = await ctx.request("tickets", "POST", "/notes", json={"text": "hello"}, irreversible=True)
    return str(reply.body["id"])
EOF
mkdir -p .config/unop
cat > .config/unop/policy.toml <<'EOF'
events = ["otel"]

[plugins.otel]
endpoint = "http://127.0.0.1:4318"
EOF
echo '{"POST https://tickets.example.com/notes": {"status": 201, "body": {"id": 7}}}' > fixtures.json
HOME=$PWD unop check workflow.py
HOME=$PWD unop run workflow.py --dry-run --fixtures fixtures.json
```

A dry run sends no trace. For a real run, put the policy lines into `~/.config/unop/policy.toml`.

## Reference

```toml
# ~/.config/unop/policy.toml
events = ["otel"]

[plugins.otel]
endpoint = "http://127.0.0.1:4318"
```

Keys: `endpoint` (default: `OTEL_EXPORTER_OTLP_ENDPOINT`, then `http://127.0.0.1:4318`), `headers` (a value `env://NAME` is a secret from the
variable `NAME`), `service` (`unop`), `timeout_s` (10), and `allow_insecure_http` (`false`). A secret header needs `https`, or `http` to this
computer. `allow_insecure_http = true` permits `http` on your own network, in an operator file only.

## The trace

- `run <workflow>`, then `step <step>`, then one span for each request, tool, and agent call. A subflow is a run below its parent.
- Attributes: `unop.run_id`, `unop.workflow`, `unop.step`, `unop.attempt`, `unop.state`, `unop.connection`, `unop.op`, `unop.target`, `unop.risk`. An
  agent call also has `gen_ai.request.model`.
- An approval, a pause, or a directive is an event of a span. The time of a request does not include the wait for a person.
- `unop` sends the trace when the run ends. A rollback adds its spans to the same trace.
- Prompts, arguments, results, and the query part of a URL are not in the trace.

If the collector does not answer, the run continues, and `unop` prints a warning. The trace of this run is then absent.
