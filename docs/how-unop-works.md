# How unop works

Think of a contractor in your house. You read the offer before the work starts. You say which rooms are open. The contractor asks before a wall comes down,
writes down each action, and can put things back. `unop` is that arrangement for an AI or a script.

## The life of a workflow

| Moment | Who | What occurs |
| --- | --- | --- |
| 1. Write | You or your AI | A file `workflow.py` says what to do, and which systems it can reach |
| 2. Read the plan | You | `unop check` lists each system, each change, and each undo. It does not run the file |
| 3. Accept | You, in a terminal | `--accept` says: this exact version can run |
| 4. Try | You or your AI | `--dry-run` goes through the steps with example answers. Nothing is sent |
| 5. Run | You, a schedule, or an event | Reads go through. Before a change, `unop` stops and asks |
| 6. Look back | You | The journal has each call and each decision. You can replay the run, or undo it |

## The parts

| Part | In plain words | Who writes it |
| --- | --- | --- |
| `workflow.py` | The job: its steps, and the doors that it wants to use | You or your AI |
| `config.toml` | Optional. Values that change often, such as a name or an address | You or your AI |
| `fixtures.json` | Example answers for a dry run | You or your AI |
| `~/.config/unop/policy.toml` | Optional. The rules of the house: the doors that can be used at all. A workflow cannot change them | Only you, the operator |
| `.runtime/` | The journal: what occurred, who approved, and when | `unop` |

A request must pass the workflow **and** the policy. Each can only say "less". If you have no policy, `unop` uses these rules: a read goes through, and a change asks you.

A secret is never in these files. A file has only its name, such as `env://CRM_TOKEN`. `unop` gets the value at the last moment, and hides it in its records.

## When must I accept?

Accept means: **"I read this version of the code, and it can start."** It approves no change in your systems.

- You accept a new workflow one time, and again after **each** change of `workflow.py` or of a setting in `config.toml`. A dry run needs it too: it sends nothing, but it executes the code.
- You do not accept again for each run, for a change of `fixtures.json`, or for a different value with `--var`.
- Only a person in a terminal can do it: `unop check workflow.py --accept`. An AI and a web page cannot. If a version is not accepted, the run stops with exit code 77.
- Exception: if your policy has a rule for each connection, tool, and plugin of the workflow, `unop` does not ask. Then a change of the code also needs no new acceptance.
  A workflow with a webhook always needs one.

## Two different questions

| | The question of the policy (`ask`) | The question of the workflow (`ctx.approve()`) |
| --- | --- | --- |
| Example | "POST `/v1/refunds` with these values. Permit?" | "The disk is 91 % full. Continue?" |
| Who asks | `unop`, before each change. Nobody must write it | The author, at a place of their choice |
| What a yes does | Permits this one exact request | The workflow continues. It permits **no** request |
| Can the author remove it? | No. Only the operator can, with `gates` in `policy.toml` | Yes, it is a line of the workflow |

Thus, if a step has `ctx.approve()` and then a `POST`, you answer two times: first the question, then the exact `POST`. Do not write `ctx.approve()` before each change. Use it for a decision that is not a request, such as
"Did you ask the team lead?", or to show an amount in clear words before the exact request.

## What can be undone

A change can name its opposite: "create a note" has "delete the note". In the file, the opposite is a function with `@wf.undo("name")`, and the change says `undo="name"`.

| Case | What is undone |
| --- | --- |
| A step fails | The changes of **this step** that have an undo, immediately |
| A step fails, and its change has no undo | It stays. The run shows that some changes remain |
| Earlier steps of the same run | They stay. You decide: `unop rollback RUN_ID`, or **Rollback** on the page |
| `unop rollback RUN_ID` | All changes of the run that have an undo, newest first |
| A change with no opposite, such as a sent mail | Nothing. The author must write `irreversible=True`, and the plan shows `IRREVERSIBLE` before you start |
| A change that a person made, or a different program | Nothing. `unop` knows only its own calls |

Advice for authors: put a change and its check into one step. If the check fails, `unop` puts the change back at once.

## Why does a command on a server ask, if it only reads?

For a web address, the type of the request says if it changes something: `GET` reads, `POST` changes. For a command over SSH, nothing says it.
`systemctl status` and `systemctl restart` are both only text. `unop` does not guess. It handles **each** command as a change with no known undo.

Thus the author writes `irreversible=True`, also for a command that only reads. It does not mean that the command is dangerous. It means: "`unop` cannot put this back".

If you know that a command only reads, permit it in your policy. Then `unop` does not ask for it:

```toml
# ~/.config/unop/policy.toml
[connections.look]
type = "ssh"
base_url = "ssh://ops@web-1.example.com"
methods = ["EXEC"]
paths = ["systemctl is-active nginx"]
gates = { EXEC = "allow" }
```

Give the commands that change something a different connection, without this `gates` line: a gate is for a complete connection. With a `[connections]` table in the
policy, `unop` refuses each connection that is not in it. Thus add the others too.

## Dry run and replay

| | Dry run | Replay |
| --- | --- | --- |
| Command | `unop run FILE --dry-run --fixtures FILE` | `unop replay RUN_ID` |
| When | Before a real run | After it |
| Answers come from | `fixtures.json` | The journal |
| Sends something | No | No, and it calls no model |
| Does not prove | That the real systems give these answers, and that a person says yes | That a new run gives the same result |

## What a crash does

`unop` writes to the journal before and after each call. After a crash, `unop resume RUN_ID` continues, and a finished step does not run again. If `unop` cannot know
whether a change arrived, and cannot repeat it safely, the run stops with `NEEDS_OPERATOR`. You look at the system and tell `unop` what you saw.

## What unop does not do

- **It is not a sandbox.** A workflow is Python code with your user rights. `unop` controls the requests that go through `ctx.request` and the tools of the agent, not
  code that goes around them. Thus you read the code before you accept it. `unop run --isolate` puts the code into a box; it needs `unop-container`.
- **It does not judge.** If you approve a wrong request, `unop` sends it.
- **It does not make a model correct.** It limits what a wrong answer can do.

Details: the [security model](security-model.md). Start: [3 ways in](getting-started.md).
