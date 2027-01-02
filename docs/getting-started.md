# 3 ways in

Each way ends with a plan that you can read and a dry run that sends nothing. Select one. You can change later: the rules are the same in all three.

| Way | For you if | You do | You type code? |
| --- | --- | --- | --- |
| [1. Your AI builds it, you decide](#1-your-ai-builds-it-you-decide) | You know the task, not Python | Say one sentence, answer `y` one time, click | No |
| [2. Start from a template](#2-start-from-a-template) | You want to see a complete example first | Four commands | Only to change it |
| [3. Straight to production parts](#3-straight-to-production-parts) | You run servers, CI, or a team | One file, then a daemon, Postgres, or a hub | Yes |

## Before you start

You need [uv](https://docs.astral.sh/uv/getting-started/installation/) and [Git](https://git-scm.com/downloads). `uv` also gets the correct Python. This page uses a copy of the
repository, because it has the examples. **In way 1, your AI can do this part:** say "Clone https://github.com/unop-sh/unop and set it up."

```bash
git clone https://github.com/unop-sh/unop && cd unop
```

```bash
uv sync --all-packages
```

The first `uv sync` downloads the packages. Its time depends on your network, and the times on this page do not include it.

Without a copy, install from PyPI with Python 3.12 or later, and write the commands of this page without `uv run`:

```bash
pip install unop                      # the core only
pip install "unop-plugins[studio]"    # also the pages in the browser
pip install "unop-plugins[import]"    # also the importer for n8n, Zapier, Make, and others
pip install "unop-plugins[all]"       # all official plugins with their libraries
```

## 1. Your AI builds it, you decide

Use an AI assistant that can run commands on your computer, for example Claude Code, Codex, or Cursor. A chat in a web page can write the file, but it cannot check it.
If you have only that, use [way 2](#2-start-from-a-template), or select **New workflow** in the browser.

### Say one sentence

Open the assistant in the folder of your copy of `unop`, and say what you want:

```text
Build a unop workflow for this article: ADDRESS OF THE PAGE
```

The same with other sources:

| You have | Say |
| --- | --- |
| A PDF or a Word file | Build a unop workflow for ~/Documents/onboarding.docx |
| A folder with a procedure and examples | Build a unop workflow for the folder ~/invoices |
| Only an idea | Build a unop workflow that adds a note to each new ticket in our ticket system |

This is sufficient. The file `AGENTS.md` sends the assistant to the skill `unop-from-docs`, which has the rules: read the pictures too, write each change with
its undo, mark each guess with `TODO`, write only names of secrets, check the plan, and then stop. It does not accept, approve, or start the workflow: that is your decision.
If your assistant does not read `AGENTS.md`, add: "Read AGENTS.md first."
To have the skills in each folder, not only in this one: `uv run unop skills install --global` copies them to `~/.agents/skills`, and `--dir PATH` to the folder that your assistant reads.

At the end, it tells you in plain words what the workflow reads and changes, and what it assumed. It also gives you the two commands of the next table.

### Then you decide

| You | Where | What occurs |
| --- | --- | --- |
| Paste the first command. Read the plan. Answer `y` to `Accept this version? [y/N]` | Terminal, one time for each version | `unop` remembers this exact version. Nothing runs |
| Paste the second command: a dry run with example answers | Terminal | You see each step. Nothing is sent |
| For buttons: `uv run unop-studio --root ~/unop-workflows`. Open the address that it prints | Terminal, then browser | The page asks for an access token. It is in the file that the command names |
| **Dry run** | Tab *Studio* | You see each step with example answers. Nothing is sent |
| **Run** | Tab *Overview*, card of the workflow | The real run starts. Before a change, it stops and waits for you |
| **Approve** or **Deny** | Tab *Overview*, *Needs you now* | You see the exact action, and if it can be undone. *Deny* stops the step |

A good plan has no part `Problems` and no word `UNKNOWN`. `Problems` lists what must be corrected first. `UNKNOWN` is a request that `unop` cannot
judge before the run.
If you see one of them, answer `n`, and give the complete plan to your AI.

To sign in, show the token in a second terminal. Copy the line, and paste it into the field *Access token*:

```bash
cat ~/.config/unop/daemon.token
```

Why one step stays in a terminal: a workflow is code with your user rights. A web page, or an AI, must not be able to accept code for you.

Before the first real run, put each secret that the plan names into the environment of the second command. Your AI can tell you how. Do not give it the value.

### Try the buttons first

This example has a mock model. It needs no key, no account, and no network. In the folder of `unop`:

```bash
uv run unop check examples/01_hello_mock.py --accept
```

```bash
uv run unop-studio --root examples
```

The second command stays open while you use the page. Open the address, sign in with the token, open the tab *Overview*, and choose **Run** at `hello-mock`. The run stops: it wants to create a note. Choose **Approve**.
Then open the run, choose **Rollback**, and confirm with **Undo the changes**. The run shows each of these actions with its time.

Next: [work with documents and spreadsheets](non-it-guide.md).

## 2. Start from a template

```bash
source .venv/bin/activate
```

```bash
mkdir -p ~/unop-workflows && cd ~/unop-workflows
```

```bash
unop init payment --template quorum-approval
```

```bash
unop check payment/workflow.py --accept
```

```bash
unop run payment/workflow.py --dry-run --fixtures payment/fixtures.json
```

`check` shows the plan and asks one time if you accept this version. The dry run shows each step, each decision, and each approval. It uses the answers in
`fixtures.json`, and no request goes out.

| Template | What it does | Asks before |
| --- | --- | --- |
| `minimal` | One step with a mock model | Nothing |
| `http-triage` | Reads a ticket, a model rates it, adds a note | The note. A rollback removes it |
| `mail-intake` | Reads the oldest unread mail, a model sums it up, moves the mail | The move. A rollback moves it back |
| `webhook-llm` | A form comes in, a model sorts it, makes a lead | The lead. A rollback removes it |
| `quorum-approval` | Releases a payment, up to a limit in the code | The payment. The operator can demand two persons |
| `ssh-remediation` | Looks at a service over SSH, restarts it if it is down | Each command, until the operator permits the ones that only read |
| `parallel-checks` | Checks three services at the same time | Nothing. It only reads |

To change one, edit `workflow.py`, or say to your AI what to change, as in way 1. The browser has the same list: **New workflow** in `unop-studio --root .`.

## 3. Straight to production parts

One file is a complete workflow. Its header names its packages, its connections, and its permitted paths. Thus `uv run FILE` works without a project:

```bash
uv run examples/01_hello_mock.py
```

| Need | Start here |
| --- | --- |
| One system: SSH, SQL, Kubernetes, mail, MCP, Vault | `unop docs ssh`, `unop docs sql`, `unop docs k8s`. Each starts with files to paste and a dry run |
| CI or a script | `unop run FILE --json`. Exit code 75: an approval is needed. Exit code 77: a person must accept the version |
| Fixed rules for all workflows of a computer | `~/.config/unop/policy.toml`, see `unop docs policy`. A workflow cannot make them wider |
| Webhooks, an HTTP API, a page | `unop-daemon --root .`, see [its README](../plugins/unop-daemon/README.md) |
| Two of three persons | [Recipe](multi-human-approvals.md) |
| The journal in PostgreSQL, with workers | [unop-postgres](../plugins/unop-postgres/README.md) |
| Many servers, one console | [Hub and nodes](enterprise-hub-node.md) |
| Model calls that always give the same answer | `unop eject RUN_ID` writes a copy of the workflow that answers from rules |

After a real run:

```bash
unop runs
```

```bash
unop logs RUN_ID
```

```bash
unop rollback RUN_ID
```

Use these in the directory where you started the run: the journal is in its folder `.runtime/`.

## If it does not work

| You see | Do this |
| --- | --- |
| Exit code 77, `the workflow is not accepted` | A person runs the command of the message in a terminal. Each change of the workflow needs this again |
| *This version is not accepted yet* on the page | The same. The message has the command to copy |
| `Problems` in the plan | Give the complete plan to your AI, or correct the lines that it names |
| `environment variable ... is not set` | A dry run works. A real run needs the variable in the terminal that starts it |
| `no journal in ...` | You are in a different directory than the run. Go to the directory where you started it. For the browser, that is the folder after `--root` |

Next: [how unop works](how-unop-works.md), in plain words.
