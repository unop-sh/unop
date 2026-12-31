# unop-cron

Start a workflow on a schedule, or when files in a directory change. It has no dependency other than `unop`.

## Quick start

Paste this into an empty directory. It sends nothing. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
trigger = "cron"

[workflow]
name = "try-cron"

[plugins.cron]
schedule = "0 9 * * mon-fri"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.step("greet")
async def greet(ctx: StepContext) -> str:
    return "hello"
EOF
unop check workflow.py
unop run workflow.py --dry-run
```

Then accept it with `unop check workflow.py --accept`, and start `unop listen workflow.py`.

## Reference

```toml
trigger = "cron"

[plugins.cron]
schedule = "0 9 * * mon-fri"      # minute hour day-of-month month day-of-week
timezone = "Europe/Berlin"        # default: UTC
```

```toml
trigger = "watch"

[plugins.watch]
path = "inbox"                    # relative to the directory where you start 'unop listen'
pattern = "*.csv"                 # default: *. The pattern is for the path below the directory
interval_s = 2                    # default: 2
existing = false                  # true: also use the files that exist at the start
```

```bash
unop listen workflow.py           # stop with Ctrl-C
```

The workflow gets the event as `ctx.vars["event"]`: `{schedule, time}`, or `{path, file, change}` with `change` = `created`,
`modified`, or `deleted`. Accept the workflow before you start. An event does not approve an action.

**Cron**
- Lists, ranges, steps, and English names: `*/15`, `1-5`, `mon,wed`, `0 0 1 jan *`. If both day fields are restricted, one match
  is sufficient, as in Unix cron.
- When the clock goes forward, a skipped fixed time runs directly after the change. When it goes back, a fixed time runs one time.
- Runs do not overlap. A time that passes during a run is skipped. After a computer sleeps, one late run starts.

**Watch**
- A file is reported when two scans in sequence find it without a change. Thus an active copy is not reported.
- Hidden files, hidden directories, and symbolic links are ignored. Do not write the output of the workflow to the same directory:
  that starts the next run.
- A change while `unop listen` does not run is not seen. Use `existing = true` and move the files that are done.
- A file name comes from outside. Do not use it as a command.

`unop listen` is a normal program. Use systemd, launchd, or a container to keep it active.
