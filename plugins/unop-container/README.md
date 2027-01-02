# unop-container

Run the Python code of a workflow in a Docker or Podman container that has no network and no secret.

## Quick start

Paste this into an empty directory. It sends nothing. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-container"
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

Then make the image of [Set up](#set-up), and use `unop run --isolate workflow.py`.

## Reference

```bash
unop run --isolate workflow.py
```

The kernel stays outside. It keeps the journal, the policy, the secrets, the plugins, and the model. The code in the container can only ask
for what `ctx` gives. The kernel decides on each request, as in each other run.

## Set up

1. Install this plugin.
2. Make the image one time. Add the packages that your workflows import:

```bash
printf 'FROM python:3.12-slim\nRUN pip install "pydantic>=2"\n' | docker build -t unop-worker -
```

## What the code can see

| Item | In the container |
| --- | --- |
| Network | None. Only the loopback interface |
| Environment variables, secrets | None |
| `workflow.py` | Read only |
| Its directory | Read only, if it contains `config.toml`. Names that start with a dot and the files of `file://` secrets are empty |
| Other files of your computer | None |
| `ctx.output_path` | The only directory that the code can change |
| Linux capabilities, new privileges | None |
| Memory, processors, processes | 512 MB, 1, 128 |

## Rules

- An acceptance for isolated runs does not permit a run with your user rights.
- A run keeps its executor: `resume`, `rollback`, and `replay` use the container again.
- Command hooks, workflow hooks, and `[plugins.*]` tables of the workflow stop the run. They can start programs outside the container. An
  operator can write the plugin tables in `~/.config/unop/policy.toml`.
- A runner object in `workflow.py` does not work, because it needs the network. Set the manifest key `runner`.
- To isolate each run, also those of `unop-daemon` and `unop listen`, write `executor = "container"` at the top of the operator policy file.

## Settings

An operator writes these keys in `~/.config/unop/policy.toml`:

```toml
[plugins.container]
program = "podman"       # default: docker, or podman if docker is absent
image = "unop-worker"
memory = "512m"
cpus = 1
pids = 128
tmp = "64m"
options = []             # more arguments for "run". They can weaken the isolation
```

## Limits

- A container shares the kernel of its computer. A defect in that kernel can break the isolation. For a virtual machine, use a runtime such as
  `options = ["--runtime", "kata"]`, or write an executor plugin: it needs two methods. See `unop docs plugins`.
- The code can still ask for a harmful action that the policy permits. Read the approvals.
- On a computer with SELinux, the container runs with `label=disable`. SELinux refuses all files of the user without it.
- Podman needs `podman` 4 or newer. Windows is not supported.
