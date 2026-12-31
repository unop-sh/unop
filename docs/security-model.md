# Security model

This page says what `unop` enforces and what it does not.

## The trust boundary

Without `--isolate`, `unop` is not a sandbox. A workflow, a hook, and a plugin are code with your user rights. After you accept a version, its Python code can read
your files and open connections without `unop`.

`unop` enforces its rules on the calls that go through it: `ctx.request`, the tools that a model calls, and secrets. A **model** has only
these calls. Thus the rules restrict a model fully, and they restrict the author only if the code uses `ctx`.

| Actor | Can | Cannot |
| --- | --- | --- |
| Operator (you, in a terminal) | Accept a version, set the policy, approve, undo | - |
| Author of a workflow | Ask for connections and tools in the manifest | Lower a gate, select the approval method, get more than the policy permits |
| Model | Call the listed tools with values | Approve, see a secret, select a new origin, change the plan |
| Text from outside: alerts, tickets, pages, `steer` | Influence what a model writes or proposes | Add authority |

If you do not trust the code, use `unop run --isolate`, or run it on a separate computer.

## The Dome: layers around a run

"Dome" is the name of this page for the layers that are around each run. It is not one more mechanism. A layer does not replace a different layer.

| Layer, from the outside | What it does | What it does not do |
| --- | --- | --- |
| Program name (`cli_name`), optional | Refuses the command line under each other name | It is not an access control. See below |
| Operator policy | Permits the origins, methods, paths, tools, and plugins, and sets the gates and limits | It does not control code that opens a connection without `ctx` |
| Acceptance | Stops a new or changed version until a person accepts it, if your rules do not cover the workflow | It does not examine the code for you |
| Gates and approvals | Refuse a call, or ask for one exact request. `unop-fido2`, `unop-touchid`, and `unop-gates` make the answer stronger. `ctx.approve()` adds a question | They do not stop a program with your user rights that runs `unop approve`, if no driver is set, or that changes the policy |
| Isolation (`--isolate`), optional | Keeps the workflow code away from the network, the secrets, and your files | A container is a weaker wall than a virtual machine |
| Journal | Records each call before it is sent, for resume, replay, and undo | It prevents nothing, and its owner can change the file |

The sections below give the details of each layer.

### An optional program name

An operator can select the only name that starts the command line:

```bash
unop alias ops          # make the name ops beside the program unop. --dir BIN_DIR selects a different directory
```

The command prints a line. Add it to `~/.config/unop/policy.toml` or `/etc/unop/policy.toml`, above the first `[table]`. `unop alias` never changes the policy.

```toml
cli_name = "ops"
```

Then `ops run workflow.py` works. `unop` and `python -m unop.cli` print `command not found` and end with exit code 127. Each `Next:` line shows `ops`.

**This is a check of a name, not an access control.** It decreases accidental use, and use by scripts that contain the name `unop`. It does not stop a determined
program: each program with your user rights can read the policy file, start the alias, or import the Python package `unop`. The real limits are the policy, the
acceptance, and the approvals.

- The key counts only in an operator file. A workflow or a workspace that contains it is refused.
- The name has 1 to 64 letters, digits, `-`, or `_`, and no `-` at its start. With a wrong name, or with different names in the two operator files, each typed
  command shows the policy error and the files to correct.
- If a policy file is not valid TOML, `unop` cannot read the name. Then the name is not checked, and each command that needs the policy fails.
- Hooks with `workflow`, `unop listen`, and the plugins that start runs continue to work. A hook with `command`, a cron table, or a script that contains `unop` needs the new name.
- `python workflow.py` and a Python program that calls `unop.cli.main([...])` are not checked. Programs of plugins, such as `unop-daemon`, keep their names.
- Some help texts, cheat sheets, and messages of plugins continue to show `unop`.
- To go back, delete the line from the policy file.

## Isolated runs

`unop run --isolate` with the plugin `unop-container` puts only the workflow code in a container. The policy, the journal, the approvals, the
secrets, and the connections stay outside.

- The code has no network and no secret. It sees its own directory, read-only, and writes only to the outputs of the run.
- Each `ctx` call goes to the `unop` process outside, which checks it as in a normal run.
- `unop` refuses a manifest with command hooks, workflow hooks, or its own `[plugins.*]` tables, because these would run outside the container.
- `executor = "container"` in the operator policy makes this the default. If the executor is absent, the run fails.
- The code can still put data in a request that your policy permits.
- A container uses the kernel of your computer. It is a weaker wall than a virtual machine.

## Authority only becomes smaller

A request must be permitted by each layer that has rules: operator (`/etc/unop/policy.toml`, `~/.config/unop/policy.toml`), then
`workspace.toml`, `config.toml` and the manifest, then the step. The strictest gate applies: `deny`, then `ask`, then `allow`.

- An unknown origin, method, path, tool, or key in a file refuses the request.
- A mutation asks for approval, unless an operator rule permits it. Only the operator can lower a gate.
- Each mutation needs an undo handler, or the word `irreversible`.

## Plugins: switch them off, or select one of two

`denied_plugins` and `allowed_plugins` are in each layer. An operator who permits only two kinds of connections writes this above the first table of `policy.toml`:

```toml
allowed_plugins = ["connection:ssh", "connection:postgres", "runner:*"]
denied_plugins = ["runner:acp"]
```

- An entry is the exact ID, or a kind with `:*`. A plugin loads only if no layer denies it, and if each layer with `allowed_plugins` has it. Thus a workflow can switch off
  more plugins, and it cannot switch on a plugin that the operator or `workspace.toml` switched off.
- The check is before the import. The code of a plugin that is off does not run, also if a different plugin asks for it.
- If a workflow switches off the approval, storage, or executor plugin that the operator selected, its run is refused. It does not run without the plugin.
- The rules are for plugins that `unop` loads. The Python code of an accepted workflow can import an installed package itself. For code that you do not trust, use `--isolate`.
- The rules do not apply to the parts of `unop` (`http`, `env`, `file`, `oauth`, `sqlite`), and not to the sign-in and the panels of a server.

If two installed plugins provide the same ID, `unop` refuses it. Only an operator file can select one:

```toml
[plugin_overrides]
"connection:ssh" = "my_ssh:CustomSsh"
```

The value must be the entry point of an installed plugin for this ID, thus the key cannot import something else. If two operator files name different values, each run is refused.
`unop check` shows each override. An override replaces trusted code: a plugin has your user rights.

The page of `unop-daemon` and `unop-studio` shows these rules in *Plugins & Guardrails*. An admin can change the two lists of a workflow there, and never a file of the operator or `workspace.toml`.

## The first run: trust on first use

If no operator rule covers a workflow, `unop` shows the plan and asks one time. The answer is stored with the path and two digests: one of
the code, and one of the manifest with `config.toml`, `workspace.toml`, hooks, routes, subflows, and agent folders. A change of one byte
asks again. Without a terminal, the exit code is 77.

An agent folder, such as `.agents`, needs the optional package `unop-agentdir`. Without the package, a workflow with such a folder does not start, because its rules and hooks would have
no effect.

If your operator rules cover a workflow, there is no question. Your rules are then the permission, also for a later version of the code.
A workflow with an enabled webhook is the exception: it asks for each version, because it can start from the network.

**Not in a digest:** Python modules that the workflow imports, and installed packages. `unop check` names each module beside the workflow that it imports.

## Approval

An approval is for one exact request: its digest contains the address, the body, and the reference of the secret. It is valid for 24
hours (`approval_ttl_s` in `[limits]`) and is used one time. A different request needs a new approval. A model or a workflow cannot approve.

A program with your user rights can run `unop approve`. The plugin `unop-codeword` makes this more difficult, but it does not stop a program that has a
free shell under your account.

A driver such as `unop-opa` or `unop-cedar` decides with your policies. If it does not decide, a person must.

These optional drivers make an approval stronger. Only the operator policy selects one:

| `approval` in the policy | An approval proves | It does not prove |
| --- | --- | --- |
| Not set: the question `[y/N]` in the terminal, or `unop approve` | A program with your user rights gave the answer | That a person was there |
| `"codeword"` | Someone knew a one-time word | Who it was |
| `"touchid"` | macOS accepted a finger that is enrolled on this Mac, at that time | Anything to a different computer: macOS gives no signature |
| `"fido2"` | A person touched a registered security key for this digest. The signature shows it | That the text on your screen was correct: the key has no screen |
| `"compose"` | Each gate that you wrote gave this result. A quorum needs different principals: system users, or owners of keys | That two principals are two human beings |

The journal records the driver, and its evidence if it has some, for example the name of the signer and the digest of the signature. The evidence is in the hash chain of the events.
None of these stops a program that can change your policy file. For that, make `/etc/unop/policy.toml` as a different user, and give the agent a different account.

### A question in a workflow

`await ctx.approve("reason")` asks for an approval in the middle of a step, without a request. It returns `True` or `False`, and the workflow decides what to do.

- It can only add a check. Each later request has its own policy decision and its own approval, also after `True`.
- All drivers of the operator must approve. `driver="fido2"` adds one more installed driver. It cannot replace a driver of the operator, and its settings come only from the operator policy.
- The reason is text of the workflow author. Read it as a claim, and not as a fact.

## Connection packs

A pack is a TOML file with connections that several workflows share: `packs = ["packs/shared.toml"]`. `unop docs packs` has the format.

- `unop` puts the connections of a pack into the file that names it, before the policy, the digests, and the plan. Thus a pack gives no authority. The operator policy and the
  workspace limits apply as if the author wrote each connection.
- A pack can have only connections. `allow_private_network`, `allow_insecure_*`, and `tls` have no effect in a pack, and `unop check` names them.
- A pack file must be below the directory of `workspace.toml`, also after links. Without this file, it must be below the directory of the workflow. A cycle is an error.
- The digest of each pack is a part of the manifest digest. A changed pack asks for a new acceptance of each workflow that uses it, if your operator rules do not cover it.
- With operator rules, a changed pack can run without a new acceptance, but only within these rules.
- `headers` of a connection are fixed text for all people to see. `unop` refuses `Authorization`, `Cookie`, headers that change the method or the path, and references to
  secrets. An operator rule must have each header with the same value.

## Secrets

- Files contain references only: `env://NAME`, `file:///path`, or the scheme of a plugin, such as `vault://`.
- The connection reads the value at the time of the call, and only for the origin that you accepted.
- `unop` replaces the value with `[REDACTED]` in the journal, logs, events, and errors: the plain, URL-encoded, and Base64 forms.
  For `Basic <base64>`, it also replaces the Base64 part, `user:password`, and the password. It does not replace a password of less than 4 characters alone.
- Redaction does not find a value that `unop` never read, a value in pieces, or a value in a different encoding.

### OAuth

`unop oauth login NAME` signs in with a browser, with PKCE and a check of `state`. A connection uses `secret_ref = "oauth://NAME"`. `unop` renews the token before its end.

- The tokens are in `~/.config/unop/oauth/NAME.json`, mode 0600. They are **not encrypted**: a program with your user rights can read them.
- The token goes only to the origins of `--origin`, or to the origin that you accepted. Use `--origin` for each profile that more than one workflow can name.
- `unop` contains no address of a provider. The optional package `unop-oauth-presets` has the addresses of some providers (`unop oauth presets`), and no application ID. You register your own application, with the smallest scopes that work.
- `unop oauth revoke NAME` deletes the tokens. Only with a `--revoke-url` does it also tell the provider.

## Network

For HTTP connections, `unop` resolves a name one time and uses that address. It refuses private, loopback, and link-local addresses, unless the
operator sets `allow_private_network`. It does not follow redirects.

A secret goes over TLS, or over `http` to this computer. For a private container or mesh network, the operator can set
`allow_insecure_http = true` for a connection or a plugin. `unop-sql` has its own key: `tls = "off"`. A workflow cannot set these keys or
`allow_private_network`: in the plugin table of a workflow, they have no effect.

### A proxy of your company

Only an operator file can set a proxy. Write the keys above the first table:

```toml
proxy_url = "http://proxy.example.com:3128"
proxy_auth_ref = "env://PROXY_LOGIN"
no_proxy = [".corp.example.com", "10.0.0.0/8"]
```

- `unop` asks the proxy for a tunnel (HTTP `CONNECT`). TLS is between this computer and the server, thus the proxy sees the name of the server, and not the request.
- `unop` ignores `HTTP_PROXY` and `HTTPS_PROXY`. A workflow that sets one of these keys does not load, and in a plugin table they have no effect.
- The login goes to the proxy without TLS, as with each proxy of this type. It never goes to the server, and `unop` redacts it.
- The proxy resolves the names. If this computer can also resolve a name, and its address is private, `unop` refuses the request as usual. If it cannot, the proxy decides.
- This computer never goes through the proxy. If two operator files have different values, `unop` refuses each request.
- It applies to `type = "http"`, to OAuth tokens, and to connection plugins that use the HTTP driver of `unop`, such as `unop-s3`. SDKs of model providers, SSH, SQL, and message brokers do not use it.

## Dry run

`unop run --dry-run` executes the Python code of an accepted workflow, and refuses network connections, new processes, and file changes outside a
temporary directory. This stops a mistake. It is not a sandbox: hostile Python code can go around it.

## Journal, replay, and undo

The journal is a SQLite file in `.runtime/`, on a local disk, if the operator selects no other storage. Events can be added, and not changed, through `unop`. A person with write
access to the file can change it: it is a record, and not proof against its owner.

If a connection breaks after a mutation was sent, its result is unknown. `unop resume` repeats the request with the same
`Idempotency-Key`. If the server ignores that key, the change can apply two times. A connection that cannot repeat safely stops the run in
`NEEDS_OPERATOR`. So does a server that gives no clear answer to each repeat. An example is a mail: look in the mailbox, then use `unop resume RUN_ID --settle CALL_ID=applied`, or `=failed`. The journal records
who said it.

A command reads the policy files at its start. If you make the policy stricter, a run or a rollback that already works keeps the earlier rules. Use
`unop kill` or `unop kill --all` to stop it now.

`unop verify-log` compares the journal with the hash chain of its events. It finds a changed or deleted row. It does not compare the times, the durations, the token counts, the error text and the fingerprint of a step, the counter of the owners (`epoch`), or a control request (`pause`, `kill`). The chain has no key: a person who can write
the file can compute a new chain. `unop resume` and `unop rollback` do this check for their run first, and send nothing if a row was changed. `unop-sign` signs the last hash. Keep its key away from the person who runs workflows.

With `unop-postgres`, the journal is in your database. The rules are the same: one owner for each run, one transaction for a state and its event, and no change of an event. The owner of
the database takes the place of the owner of the file. For a database on a different computer, the default is TLS (`sslmode=require`), unless your address says something else. That does not check the certificate:
use `sslmode=verify-full`. The variables of a job for `unop-worker` are in the table as you wrote them.

An undo is a new action that you define. It cannot take back an email or a read of data. The approval of a call includes its undo. If a gate permits the call without a
question, a request of its undo with the gate `ask` needs its own approval, and fails without a terminal. `unop check` shows this case.

`unop` deletes a run only with `unop journal prune`. The journal keeps the last hash of a deleted run, so `unop verify-log` can compare it with an archive. An archive has all data of a run, with known secrets
removed. It is not encrypted: protect the file as you protect the journal.

## Mail

- The recipient is the path of the request, thus `paths` in the policy decides who can get mail. One request has one recipient, and no hidden one.
- Without TLS and a valid certificate, `unop-mail` sends no password and no mail. Only an operator file can permit an exception.
- The text of a received mail is not trusted. A model that reads it can follow its instructions. The policy and the approvals limit the result.

## Programs with a network port

`unop-daemon`, `unop-studio`, `unop-hub`, `unop-graphql`, and `unop-a2a-server` listen on `127.0.0.1` by default and need a token. They check `Host` and `Origin`. The daemon
and the hub have optional TLS and mTLS (`--tls-cert`, `--tls-key`, `--tls-client-ca`), and `unop-studio` has the same. `unop-graphql` and `unop-a2a-server` have none. A person
with the token can approve through the daemon or the hub, but cannot accept a new version. `unop-graphql` can only read.

- One token opens all workspaces of a daemon. Workspaces separate journals and stops. They do not separate users. The optional
  package `unop-access` adds users with roles. A role limits the HTTP API only, not a person with a shell on the server.
- With OIDC, the server checks the signature, the issuer, the audience, the time, and the nonce of a token. It accepts RS256 and ES256 only. A session on the page lasts
  8 hours (`session_s`): if you remove a person at the provider, the session continues until its end, or until an admin ends it with the tab *Sessions* or `unop-remote revoke-user`.
- With a trusted proxy, each program at an address in `networks` can be each user. Let only the proxy reach the port, and let it remove these headers from requests of clients.
- `unop-studio` changes files only through `unop check`, and only for `actions = ["edit"]`. A changed version needs a new acceptance in a terminal. If your operator rules cover
  the workflow, no acceptance is necessary, and the studio refuses a new `command` of a hook. With roles, a change needs `admin`.
- `ui_dir` is public before the sign-in. A UI panel is trusted code with all rights of the page.
- `sql_root` of the hub lets a person with the hub token read the full journal of that workspace. It is off by default.

## Windows

The core uses file locks and process groups of Windows. These items are different:

- `chmod 600` gives no protection there. The files in `%USERPROFILE%\.config\unop` have the protection of your profile directory. Do not move them to a shared directory.
- `unop` cannot check that a different user cannot read or own a file, and it does not refuse such a file.
- A hook with a text `command` needs `sh`, for example from Git for Windows. A list such as `["python", "check.py"]` needs none.
- `unop-tui` needs a POSIX terminal.
- Tested with the Windows version of Python under Wine, and not on a real Windows computer.

## Not available in v0.1

- Isolation without a plugin. `--isolate` needs `unop-container`, and it is off by default.
- SAML and SCIM. `unop-access` has tokens, OIDC, and a trusted proxy, which can speak SAML. A different plugin can provide `access:users`.
- Encryption of the journal, its archives, and the OAuth tokens on the disk.
- TLS for `unop-graphql` and `unop-a2a-server`.
- Rate limits for wrong tokens. A token has 32 characters or more, thus a person cannot guess it.
