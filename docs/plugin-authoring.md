# Make a plugin with two files

A plugin adds one mechanism: a model runner, a connection type, a secret store, an approval method, an event sink, a memory, a tool set, or a
trigger. This example writes each event to a text file.

## 1. The two files

`plugin.toml`:

```toml
[plugin]
provides = ["events:textlog"]
entrypoint = "plugin:TextLog"
```

`plugin.py`:

```python
"""Write one line for each unop event to a text file."""
from pathlib import Path


class TextLog:
    def __init__(self, file: str = "unop.log") -> None:
        self.file = Path(file)  # no effect here: unop check also calls the constructor

    async def emit(self, seq: int, event_type: str, payload) -> None:
        with self.file.open("a") as log:
            log.write(f"{seq} {event_type} {payload.get('step') or ''}\n")
```

`provides` is `<seam>:<name>`. The class has the methods of one protocol in `unop.contracts`. It needs no base class.

## 2. Test it

`test_plugin.py`, in the same directory:

```python
import asyncio

from plugin import TextLog


def test_one_line_for_each_event(tmp_path):
    log = TextLog(str(tmp_path / "x.log"))
    asyncio.run(log.emit(1, "run.RUNNING", {}))
    asyncio.run(log.emit(2, "step.failed", {"step": "save"}))
    assert (tmp_path / "x.log").read_text(encoding="utf-8") == "1 run.RUNNING \n2 step.failed save\n"
```

```bash
python -m pytest -q test_plugin.py
```

## 3. Install it

Commit the files in a Git repository. Then:

```bash
unop plugin add https://git.example.com/you/unop-textlog
```

Add `@v1.0.0` or `@<commit>` to pin a version. Add `#subdirectory=plugins/unop-foo` for a plugin in a folder of a larger repository. You can also paste the
page URL of a tag, a commit, or a folder. The folder must contain `plugin.toml`. A URL with a password or a token is refused.

The path of a Git repository on this computer also works. `unop` asks first, because a plugin gets your full user rights. It does not install Python dependencies.

## 4. Select it

An installed plugin does nothing until a file selects it. In the manifest, `config.toml`, or the operator policy:

```toml
events = ["textlog"]

[plugins.textlog]
file = "events.log"
```

The keys of `[plugins.textlog]` are the arguments of the constructor. `unop check` shows the plugin and its settings.

## The kernel seams

| Plugin ID | Protocol | Selected by |
| --- | --- | --- |
| `runner:<name>` | `AgentRunner` | `runner = "<name>"` |
| `connection:<type>` | `ConnectionDriver` | `type = "<type>"` in a connection |
| `secret:<scheme>` | `SecretProvider` | `secret_ref = "<scheme>://..."` |
| `approval:<name>` | `ApprovalDriver` | `approval = "<name>"`, in the operator policy only, or `ctx.approve("...", driver="<name>")` for one more question |
| `events:<name>` | `EventSink` | `events = ["<name>"]` |
| `session:<name>` | `SessionDriver` | `session = "<name>"` |
| `tools:<set>` | `ToolProvider` | `tools = ["<set>__<tool>"]` |
| `trigger:<name>` | `TriggerDriver` | `trigger = "<name>"` and `unop listen` |
| `executor:<name>` | `Executor` | `executor = "<name>"`, in the operator policy only, or `unop run --isolate` |
| `storage:<name>` | `StorageDriver` (`JournalStore`, `WorkQueue`) | `storage = "<name>"`, in the operator policy only |
| `compress:<name>` | `Compressor` | `compression = "<name>"` in `[retention]`, in the operator policy only, or `unop journal archive --compress <name>` |
| `archive:<name>` | `ArchiveSink` | `archive = "<name>"` in `[retention]`, in the operator policy only |
| `folder:<name>` | `FolderReader` | `agent_dirs = [...]`, or a folder `.agents`. Only one can be installed |
| `pack:<name>` | A function that returns the tables of a connection pack | `packs = ["pack:<name>"]` |
| `oauth_presets:<name>` | A function that returns the presets | `unop oauth login --preset NAME` |

Two more IDs are not kernel seams. The daemon and the hub use them, not a workflow: `access:users` (users and roles) and `ui:<name>` (a panel).

A program with the name `unop-<name>` in your package also starts with `unop <name>`.

## Rules

1. The constructor has no effect. It opens no connection, reads no secret, and starts no process.
2. A connection that is not sure if an action occurred returns the effect `unknown`, and not `none`.
3. A connection refuses an operand that the server can read as two actions, for example a shell character.
4. An event can arrive two times. Use `seq` to remove duplicates.
5. Do not put a secret value in an error or a result.

For a package with dependencies, use the entry-point group `unop.plugins` in `pyproject.toml`. [`plugins/unop-events`](../plugins/unop-events) is a
small example. `unop skills unop-plugin-author` has all rules for each seam, for you or for your AI assistant.
