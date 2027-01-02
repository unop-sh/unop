# Two of three persons must approve

One computer runs `unop-daemon`. Three persons sign in with a browser, and two of them must approve each action. No person needs a hardware key.
You need `unop-gates` (the rule), `unop-daemon` (the page), and `unop-access` (the persons):

```sh
uv pip install "unop-plugins[gates,daemon,access]"
```

An automated test runs each `bash` block of this page and compares the output.

## 1. The rule

The operator does steps 1 to 4 on the computer that runs the server. `set -C` stops the command if you have this file already. Then add the lines to your file.

```bash
mkdir -p ~/.config/unop ~/two-persons
(set -C; cat > ~/.config/unop/policy.toml <<'END'
approval = "compose"

[plugins.compose]
quorum = { required = 2, drivers = ["terminal", "terminal", "terminal"] }
trust_as = true
END
)
```

- `terminal` is the answer of a person: in a terminal, with `unop approve`, or on the page. Three times `terminal` is three places for three different persons.
- `trust_as = true` is necessary here. All persons use the system user of the server, and without this line they are one person. With it, `unop` trusts the names
  that the server signs in. Thus nobody except the operator can have a shell as this system user: such a person can answer with each name.
- The rule applies to each workflow of this system user. A workflow cannot change it.

## 2. The persons

Each person gets a separate token. `approver` can approve and deny. `operator` can start a run. See the
[roles](../plugins/unop-access/README.md).

```bash
(umask 077; for name in requester alice bob carol; do openssl rand -hex 32 > ~/.config/unop/$name.token; done)
(set -C; cat > ~/.config/unop/daemon.toml <<END
[users.requester]
token_ref = "file://$HOME/.config/unop/requester.token"
role = "operator"

[users.alice]
token_ref = "file://$HOME/.config/unop/alice.token"
role = "approver"

[users.bob]
token_ref = "file://$HOME/.config/unop/bob.token"
role = "approver"

[users.carol]
token_ref = "file://$HOME/.config/unop/carol.token"
role = "approver"
END
)
```

Give each person their token through a private channel, for example a password manager. An organization with an identity provider needs no tokens:
[unop-access](../plugins/unop-access/README.md#sign-in-with-an-identity-provider-oidc) has the sign-in with OIDC.

## 3. The workflow

This example asks one question, so that you can try it without a payment service. A real `POST` in a workflow gets the same rule without `ctx.approve`.

```bash
cat > ~/two-persons/release.py <<'END'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "release"
# ///
from unop import Workflow

wf = Workflow()


@wf.step("release")
async def release(ctx) -> str:
    if not await ctx.approve("Release payment pay-1001 of 250 EUR?"):
        return "not released"
    return "released"


if __name__ == "__main__":
    wf.cli()
END
```

Read the plan, and answer `y` to accept this version. `unop` asks for this in a terminal only, and again after each change of the file:

```bash
unop check ~/two-persons/release.py --accept
```

## 4. The server

```bash
unop-daemon --root ~/two-persons
```

It listens on this computer only. For other computers, put it behind HTTPS. See [the security model](security-model.md#programs-with-a-network-port).

## 5. Approve on the page

1. The requester opens `http://127.0.0.1:7070`, signs in with their token, and chooses *Run*. The page of the requester has no button *Approve*.
2. Alice signs in and chooses *Approve*. The page shows *1 of 2 distinct principals approved*, and Alice has no second *Approve*.
3. Bob signs in and chooses *Approve*. The run continues. The run shows who approved, the time that it worked, and the time that it waited.

*Sign out* is at the top of the page, for persons who use the same computer.

## The same with commands

Do this in a second terminal. `api alice ...` sends a request with the token of Alice.

```bash
cd ~/two-persons
api() { curl -s "http://127.0.0.1:7070/api/$2" -H "Authorization: Bearer $(cat ~/.config/unop/$1.token)" "${@:3}"; echo; }
first() { api alice approvals | python3 -c 'import json, sys; print(json.load(sys.stdin)[0]["approval_id"])'; }
api requester runs -d '{"path": "release.py"}'
```

```text
{"run_id": "...", "state": "..."}
```

The requester cannot approve:

```bash
id=$(first)
api requester "approvals/$id" -d '{"grant": true}'
```

```text
{"error": "the user requester cannot do this"}
```

Alice approves. The run waits for a second person:

```bash
api alice "approvals/$id" -d '{"grant": true}'
```

```text
{"run_id": "...", "state": "WAITING_APPROVAL"}
```

A second answer of Alice does not count:

```bash
api alice "approvals/$id" -d '{"grant": true}'
```

```text
{"error": "quorum 2/3: terminal#2 waits for a different person. alice (uid:...) already answered: terminal (alice (uid:...))"}
```

Bob approves, and the run continues:

```bash
api bob "approvals/$id" -d '{"grant": true}'
```

```text
{"run_id": "...", "state": "..."}
```

The journal has both names. `unop verify-log` finds a change of the journal:

```bash
run=$(api alice 'runs?limit=1' | python3 -c 'import json, sys; print(json.load(sys.stdin)[0]["run_id"])')
api alice "runs/$run" | python3 -c 'import json, sys; run = json.load(sys.stdin); print(run["output"]); print(run["steps"][0]["calls"][0]["decided_by"])'
unop verify-log "$run"
```

```text
released
compose (quorum 2/3: terminal (alice (uid:...)), terminal#2 (bob (uid:...)))
...
```

## A denial wins

One *Deny* of an approver stops the action at once, also after an approval. More approvals cannot change it:

```bash
api requester runs -d '{"path": "release.py"}'
```

```text
{"run_id": "...", "state": "..."}
```

```bash
id=$(first)
api alice "approvals/$id" -d '{"grant": true}'
api bob "approvals/$id" -d '{"grant": false}'
api carol "approvals/$id" -d '{"grant": true}'
```

```text
{"run_id": "...", "state": "WAITING_APPROVAL"}
{"run_id": "...", "state": "..."}
{"error": "approval ... does not exist, is expired, or has a decision. 'unop runs' lists the runs, and 'unop resume RUN_ID' shows the open approvals of a run"}
```

`ctx.approve` returns `False`, and the output is `not released`. A denied `POST` stops its step, and nothing is sent.

## If it does not work

| You see | Do this |
| --- | --- |
| `waits for a different person`, but it is a different person | `trust_as = true` is absent from `[plugins.compose]` |
| `the user ... cannot do this` | The role of this person does not have the right. Change `role`, and start the server again |
| `[users] and [access] need a plugin` | `uv pip install "unop-plugins[daemon,access]"` |
| The page asks for the token again | The operator changed the token, or the person signed out |

More rules, such as a policy server or a security key as one of the answers: `unop docs gates`.
