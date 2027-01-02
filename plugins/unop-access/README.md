# unop-access

Optional. Users, roles, and sessions that end at once, for `unop-daemon` and `unop-hub`. Without it, each server has one token, and that token can do everything.

## Quick start

Paste this into an empty directory. It sends nothing. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-access"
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
mkdir -p .config/unop
cat > .config/unop/daemon.toml <<'EOF'
[users.alice]
token_ref = "env://ALICE_TOKEN"
role = "approver"
EOF
unop check workflow.py
unop run workflow.py --dry-run
```

Then start the server with this user. `HOME=$PWD` keeps your own settings as they are:

```bash
HOME=$PWD ALICE_TOKEN=$(openssl rand -hex 32) unop-daemon --root .
```

## Reference

```bash
uv pip install "unop-plugins[daemon,access]"
```

```toml
# ~/.config/unop/daemon.toml, or hub.toml
[users.alice]
token_ref = "env://ALICE_TOKEN"     # or file:///path. 32 characters or more
role = "approver"
```

| Role | Can do |
| --- | --- |
| `viewer` | Read |
| `operator` | Read, and run, pause, resume, settle, steer, replay, fork |
| `approver` | Read, and approve or deny |
| `admin` | Everything: also rollback, kill, kill-all, rearm, and SQL in the hub |

- The token in `daemon.token` or `hub.token` stays an `admin` with the name `admin`.
- A request without the right gets status 403. An address that this plugin does not know needs `admin`.
- The journal records the user: `alice (uid:501)`. The second part is the system user of the server. A request through a hub is `admin/alice (uid:501)`: the
  hub signed in as `admin`, and says that the user is `alice`.
- The page shows the name of the user, *Sign out*, and only the actions that this user can do. The server decides again for each request.
- A change of a user or of a token needs a restart of the server.
- A role is for the HTTP API only. A person with a shell on the server has the rights of the system user.

## Sessions, and how to end them

The server keeps a list of each browser that is signed in, and of each laptop that is connected with `unop-remote`. It works also without `[users]`. There is nothing to configure.

| Who | Can end |
| --- | --- |
| Each user | The own sessions: *Sign out*, the tab *Sessions* on the page, or `unop-remote disconnect` |
| `admin` | One session, all sessions of a user, or all sessions: the tab *Sessions*, or `unop-remote revoke`, `revoke-user`, `revoke-all` |

The next request of an ended session gets status 401, without a restart. An open event stream ends in less than a second. Runs that the session started continue.

**An ended session is not a blocked person.** The own token of the user, or the account at your identity provider, can make a new session. To keep a person out: remove the
person from `[users]` or from the group at the provider, restart the server for a change of `[users]`, and then use `revoke-user`. A bearer JWT of the provider is valid until its `exp`.

The name of a user is as on the page: `alice`, or `oidc:ann@example.com`.

| Session | Ends at the latest after |
| --- | --- |
| Laptop | 8 hours, or the `--ttl` of the user. The maximum is `session_max_s` |
| Browser, signed in with a token | `session_max_s` |
| Each session of an OIDC user | `session_s` of `[access.oidc]` |

```toml
# ~/.config/unop/daemon.toml, or hub.toml. Before the first [table]
session_max_s = 604800     # the default: 7 days
```

- The list is `daemon_sessions.db` or `hub_sessions.db` in `~/.config/unop`, with mode 0600. It has the SHA-256 of each session token, not the token. If the server cannot
  read the list, it refuses each session with status 503.
- A session also ends if the token or the role of its user changes, if its `[access.*]` table changes, or if the token of the server changes.
- A lease cannot make a lease. A lease that a page made ends with the session of that page. The value of a cookie is not accepted as a bearer token.
- `revoke-all` does not change the token of the server, thus the owner keeps the control.
- Each new session and each end is in the table `audit`: the time, who, `mint` or `revoke`, the session, its user, and its label. Nothing deletes these rows.

```bash
sqlite3 ~/.config/unop/daemon_sessions.db "SELECT datetime(at, 'unixepoch'), who, action, user, label FROM audit"
```

## Sign-in with an identity provider (OIDC)

Off until `[access.oidc]` is present. Install it with `uv pip install "unop-plugins[access]"`.

```toml
# ~/.config/unop/daemon.toml, or hub.toml
[access.oidc]
issuer = "https://idp.example.com"                          # exactly as the provider writes it
client_id = "unop"
client_secret_ref = "env://OIDC_SECRET"                     # leave it out for a public client. PKCE is always on
redirect_uri = "https://unop.example.com/login/callback"    # register it at the provider. Put the name in allowed_hosts (hub: console_hosts) too

[access.oidc.roles]      # group -> role. A person with several groups gets the rights of each
sre-oncall = "approver"
platform = "admin"
"*" = "viewer"           # optional: each person who signed in

[access.oidc.users]      # optional: name -> role, for a provider that sends no groups
"ann@example.com" = "admin"
```

The page then shows *Sign in with your organization*. A program sends a token of the same provider as `Authorization: Bearer <JWT>`.

| Optional key | Default | Use |
| --- | --- | --- |
| `groups_claim` | `groups` | `realm_access.roles` for Keycloak. A full address, for example `https://example.com/roles`, is also possible |
| `name_claim` | `email` | The name in the journal. Without `email_verified = true` in the token: `sub`. If your provider does not send this claim, give the roles to the `sub` or to groups |
| `scope` | `openid email profile` | Some providers send groups only with an additional scope |
| `audiences` | the `client_id` | Permitted `aud` values of bearer tokens |
| `session_s` | `28800` | The life of a session on the page. The provider is not asked again before its end |
| `client_auth` | `post` | `basic`: send the client secret in a header |
| `allow_private_network` | `false` | The provider is in your own network |

The server accepts RS256 and ES256 only. It checks the signature, `iss`, `aud`, `exp`, `nbf`, and the nonce of the sign-in. A wrong or expired token gets status 401.
A person without a role gets status 403. If the provider gives no answer, new sign-ins and bearer tokens get status 503. The token of the server continues to work.

See [Sessions, and how to end them](#sessions-and-how-to-end-them) for the end of a session before `session_s`.

## Sign-in at a proxy

For Authelia, oauth2-proxy, Pomerium, Cloudflare Access, or any proxy that signs in persons and sends their names in a header.

```toml
[access.proxy]
networks = ["10.0.0.5/32"]             # the proxy only. Requests from other addresses cannot use the headers
user_header = "X-Forwarded-User"       # the default
groups_header = "X-Forwarded-Groups"   # the default. A list with commas

[access.proxy.roles]
sre = "approver"
```

- Each program at an address in `networks` can be each user. Do not write the address of a computer that other persons use. `127.0.0.1/32` trusts each program
  on the server.
- The proxy must remove these headers from the request of the client. unop refuses a request with two of them.
- The proxy must keep the `Host` header, or `allowed_hosts` must have its name. A POST without a bearer token needs an `Origin` header.

The journal shows where a name comes from: `oidc:ann@example.com (uid:501)` or `proxy:ann (uid:501)`. Thus it cannot be the same as a name in `[users]`.

## Different rules

The servers do not know roles. They load the plugin that provides `access:users`. For rules that are not here, remove this package and install one
that provides the same ID. `[users]` goes to it without a change:

```python
class Access:
    def __init__(self, token, users, label): ...   # the token of the server, the [users] table, a name for the cookie. Raise to stop the start.
                                                   # With [access] in the file, that table is a fourth argument
    def by_token(self, value): ...                 # an object with .name, or None
    def by_cookie(self, value): ...
    def cookie(self, token): ...                   # the cookie value for a token
    def permits(self, who, method, path): ...      # True or False
    def secrets(self): ...                         # values that no answer can contain
    # Optional:
    def recall(self, name, roles): ...             # for sessions: (the user, a text that changes with the credential, maximum seconds or None). None: gone
    def by_proxy(self, address, headers): ...      # the user of a request from a trusted address, or None
    sso, secure = True, True                       # the page shows a sign-in button. The cookie is for https only
    def start(self): ...                           # the address of the identity provider, and a value for the browser
    def finish(self, query, value): ...            # the cookie value for the session
```

An exception with an integer `status` becomes the answer to the client. A user needs `.name` and `.roles` for a session.

`access:sessions` keeps the list. Without it, or without `recall`, a cookie cannot end before its time: *Sign out* then removes it from the browser only, and `unop-remote connect`
is refused. A server with neither `[users]` nor this list makes a new cookie at each start and each *Sign out*, which signs out all browsers.
