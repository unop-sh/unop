# AGENTS.md — AI Assistant Guide for `unop`

`unop` is a file-first, unopinionated workflow runtime (`core/` = zero vendor SDKs, `plugins/` = independent flat packages).

## 1. Setup
```bash
uv sync --all-packages
```

## 2. Built-In Skills (Read Before Authoring)
A user can ask in one plain sentence: "Build a unop workflow for this article: <URL>", or the same with a PDF, a Word file, a folder, or a task in words.
That is a complete request. Do not ask for a longer prompt or for a format:
1. Run `uv run unop skills unop-from-docs` and follow it from section 1 to section 6. It has all the rules: how to read each type of source, pictures included, what to do with gaps, and the three files.
2. Write to a new folder, `~/unop-workflows/<name>` if the user names none. Do not write into this repository. To change an example, first copy its folder there, and read its `README.md`.
3. Stop at the acceptance. Give the report of section 8 with the two next commands for the user, as `cd <this folder> && uv run unop ...`. After the user accepts, do the dry run of section 7.

`uv run unop skills install --global` copies all five to `~/.agents/skills`, and `--dir PATH` to the folder that your assistant reads. It never replaces a file without `--force`.
Without an install, run `uv run unop skills <name>` to load the exact playbook for the user's request:
- `unop-from-docs` — Convert a runbook, incident spec, RFC, or JSON into a verified `workflow.py`, `config.toml`, named `@wf.undo` handlers, and mock fixtures.
- `unop-connect` — Wire any HTTP/SSH/MCP/custom external system safely with scoped connections and secret references.
- `unop-find-or-build` — Match an existing workflow in a workspace, or scaffold and verify a new one.
- `unop-plugin-author` — Build and test an independent `unop-<name>` plugin (`module-root = ""`, entry-point group `unop.plugins`).
- `unop-workspace-docs` — Generate a static HTML + Markdown runbook catalog via `unop-site build` without executing workflow code.

## 3. Live Reference Commands
- `uv run unop schema config|connections|policy` — Machine-readable JSON Schemas (never guess keys; unknown core policy keys deny all requests).
- `uv run unop docs workflow|connections|packs|oauth|policy|approval|cli|replay|logs|rollback|agents|hooks|flow|plugins|rag` — Offline cheat sheets.
- `uv run unop docs <plugin>` (`ssh`, `sql`, `k8s`, ...) — The README of a plugin. Its section "Quick start" is a complete `config.toml`, `workflow.py`, check, and dry run.
- Over HTTP, `unop-daemon` gives the same with its token: `GET /api/docs`, `/api/schema`, `/api/skills`, `/api/plugins`, `/api/workflows/plan?path=`, and `POST /api/runs` with `"dry_run": true` and `"fixtures"`. `GET /api/openapi.json` (OpenAPI 3.1) describes each address of the daemon, and also of `unop-hub`.
- Connections that several workflows share are in a connection pack: `packs = [...]`, see `uv run unop docs packs`. `unop-connectors list` shows packs for known products.
- The user has an export of n8n, Make, Zapier, Jira, GitHub Actions, or a similar product: `uv run unop-import FILE --out FOLDER`, then read its `MIGRATION_REPORT.md`. Do not convert it by hand. See `uv run unop docs import`.
- An agent folder (`.agents`, or a name in `agent_dirs`) needs the package `unop-agentdir`. `unop oauth login --preset` needs `unop-oauth-presets`. Core reads neither.
- `approval = "compose"` needs the package `unop-gates`. Its gates are in `[plugins.compose]` of the operator policy only.
- `await ctx.approve("reason")` in a step asks the operator and returns `True` or `False`. It never permits a later request.
- `[tool.unop.webhook]` (`enabled`, `secret_ref`, optional `name`) gives a workflow its own `POST /hooks/<name>`. It is off by default. Do not enable it unless the user asks for it.
- `unop oauth login NAME` needs the browser of the owner. Do not run it for them: write `secret_ref = "oauth://NAME"` and tell them the command.
- `unop-studio --root <workspace>` shows a workflow as a graph. Its changes go to the same files, after `unop check`.

- Exit codes: 0 success, 1 failed, 2 wrong command line, 75 approval needed, 77 acceptance needed, 127 the operator permits a different program name only (`cli_name`). For 127, ask the user for the name. Do not go around it.
- `unop journal prune` deletes runs and cannot be undone. Do not run it unless the user asks for it.
- [plugins/README.md](plugins/README.md) lists each plugin with its exact IDs and programs.

## 4. Mandatory Build & Proof Loop
1. Generate the workflow (`workflow.py` + `config.toml` + `fixtures.json`). Never put secret values in files—use `env://NAME`, `file:///path`, or a `SecretProvider` scheme (`vault://...`).
2. Run `uv run unop check <workflow.py>` and show the **Authority & Flow Plan** to the user. Fix any `UNKNOWN` request or missing undo handler.
3. Let the human operator accept the code in a terminal (`unop check <workflow.py> --accept`). An agent must never bypass operator acceptance or approve live production mutations.
4. Prove the flow safely via `uv run unop run <workflow.py> --dry-run --fixtures <fixtures.json>` (zero network I/O, temp-dir isolated).
5. For live runs, inspect with `unop runs`, `unop logs <run_id> -f --jsonl`, `unop replay <run_id>`, and `unop rollback <run_id>`. On a terminal, the lines are shortened: `-v` prints complete addresses and IDs. A pipe always gets them.

## 5. Repo Invariants (If Editing `unop` Itself)
- Never add third-party vendor SDKs to `core/pyproject.toml` or `core/unop/` (keep `core/tests/test_zero_vendor_imports.py` green).
- Never put a vendor name, a vendor URL, or a parser of a harness folder in `core/unop/`. The same test checks it.
- Keep flat package layout (`core/unop/`, `plugins/unop-<name>/<pkg>/`, `module-root = ""`). Never create `src/` directories.
- Run `uv run pytest -q core/tests/test_zero_vendor_imports.py core/tests/test_contracts.py` after any core change.
- If you change an entry point, a program, or a document, run `uv run pytest -q tests/integration/test_docs.py`.
