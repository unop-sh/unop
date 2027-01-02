# unop-oauth-presets

Public addresses of OAuth 2.0 providers for `unop oauth login`.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-oauth-presets"

[connections.work]
base_url = "https://api.github.com"
methods = ["GET"]
paths = ["/user"]
secret_ref = "oauth://work"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.step("me")
async def me(ctx: StepContext) -> str:
    return str((await ctx.request("work", "GET", "/user")).body["login"])
EOF
echo '{"GET *": {"body": {"login": "ann"}}}' > fixtures.json
unop check workflow.py
unop run workflow.py --dry-run --fixtures fixtures.json
```

A dry run needs no sign-in. For a real run, sign in one time with `unop oauth login`, as shown below.

## Reference

```bash
uv add "unop-plugins[oauth-presets]"
unop oauth presets
unop oauth login work --preset github --client-id ID --client-secret-ref env://CLIENT_SECRET
```

1. Register an application with the provider. Its page gives the client ID.
2. Give the client ID, and a reference to the client secret, to `unop oauth login`.
3. Write `secret_ref = "oauth://work"` in the connection.

- The package has addresses and default scopes only. It has no client ID and no secret.
- `--scope`, `--auth-url`, and `--token-url` replace a value of the preset.
- For the preset `notion`, also give `--client-auth basic`.
- For a provider that is not in the list, give `--auth-url` and `--token-url`. You do not need this package for that.

A plugin of your own can add presets: a function without arguments, with the entry point `oauth_presets:<name>` in the group `unop.plugins`. It returns
`{name: {"auth_url": ..., "token_url": ..., "default_scopes": ...}}`. If two plugins have the same preset, `unop` refuses both.
