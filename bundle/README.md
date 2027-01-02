# unop-plugins

The 47 official plugins of [`unop`](https://github.com/unop-sh/unop), a file-first workflow runtime, in one package. An extra adds what one plugin needs:

```bash
pip install "unop-plugins[studio]"
```

```bash
pip install "unop-plugins[ssh,sql,import]"
```

```bash
pip install "unop-plugins[all]"
```

The code of each plugin is always in the package, and a plugin that nothing uses is not loaded. Without its extra, a plugin that needs a library of a
different project stops with `No module named ...`: install the extra. `ai` is all model runners, and `all` is everything.

The page of each plugin has a quick start, its settings, and its limits.

| Extra | Use |
| --- | --- |
| [`openai`](https://github.com/unop-sh/unop/tree/main/plugins/unop-openai) | Models with the OpenAI Agents SDK |
| [`anthropic`](https://github.com/unop-sh/unop/tree/main/plugins/unop-anthropic) | Models with the Anthropic SDK |
| [`gemini`](https://github.com/unop-sh/unop/tree/main/plugins/unop-gemini) | Google Gemini with the official SDK, also on Vertex AI |
| [`xai`](https://github.com/unop-sh/unop/tree/main/plugins/unop-xai) | Grok with the official SDK |
| [`mistral`](https://github.com/unop-sh/unop/tree/main/plugins/unop-mistral) | Models of Mistral AI with the official SDK |
| [`cohere`](https://github.com/unop-sh/unop/tree/main/plugins/unop-cohere) | Command models with citations, and rerank and embed, with the official SDK |
| [`openai-compat`](https://github.com/unop-sh/unop/tree/main/plugins/unop-openai-compat) | Each server with the OpenAI chat format, for example Ollama, OpenRouter, or vLLM. The connection has the other endpoints: decisions, embeddings, rerank, responses, images, and audio |
| [`router`](https://github.com/unop-sh/unop/tree/main/plugins/unop-router) | A cheap model first, a different one if needed, and a daily limit |
| [`acp`](https://github.com/unop-sh/unop/tree/main/plugins/unop-acp) | An agent harness that speaks the Agent Client Protocol. Its `unop` tools go through policy, approval, journal, and undo. Its own actions do not: isolate it |
| [`eject`](https://github.com/unop-sh/unop/tree/main/plugins/unop-eject) | Turn runs that succeeded into a workflow that answers from rules |
| [`ssh`](https://github.com/unop-sh/unop/tree/main/plugins/unop-ssh) | Restricted commands on a server |
| [`k8s`](https://github.com/unop-sh/unop/tree/main/plugins/unop-k8s) | Kubernetes, with rules for namespace, kind, and verb |
| [`snmp`](https://github.com/unop-sh/unop/tree/main/plugins/unop-snmp) | Values of switches, routers, and power supplies, with rules for each OID, and runs from traps. SNMP version 3 and 2c |
| [`ldap`](https://github.com/unop-sh/unop/tree/main/plugins/unop-ldap) | Users and groups in OpenLDAP and Active Directory, with rules for the base DN and the attributes, and with undo |
| [`syslog`](https://github.com/unop-sh/unop/tree/main/plugins/unop-syslog) | Start runs from syslog messages, and send events to Splunk, Sentinel, Graylog, or rsyslog, with RFC 5424 over UDP, TCP, and TLS |
| [`sql`](https://github.com/unop-sh/unop/tree/main/plugins/unop-sql) | Read-only queries, and changes in one transaction |
| [`s3`](https://github.com/unop-sh/unop/tree/main/plugins/unop-s3) | Files in S3, R2, MinIO, Ceph, and Google Cloud Storage, with rules for bucket and prefix |
| [`vector`](https://github.com/unop-sh/unop/tree/main/plugins/unop-vector) | Search texts by meaning, with rules for each collection. SQLite, or PostgreSQL with pgvector |
| [`mail`](https://github.com/unop-sh/unop/tree/main/plugins/unop-mail) | Send mail to permitted addresses, read mail, and start runs from new mail |
| [`queue`](https://github.com/unop-sh/unop/tree/main/plugins/unop-queue) | Send and read messages, start runs from them, and publish events, with Redis Streams, NATS, MQTT, RabbitMQ, and Kafka |
| [`mcp`](https://github.com/unop-sh/unop/tree/main/plugins/unop-mcp) | Tools of MCP servers, runs from their notifications, and events to them |
| [`a2a`](https://github.com/unop-sh/unop/tree/main/plugins/unop-a2a) | Tasks for remote agents, and accepted workflows as an agent, with the Agent2Agent protocol |
| [`events`](https://github.com/unop-sh/unop/tree/main/plugins/unop-events) | Send events to ntfy, Slack, Discord, or a REST service. `sink:http` is a second name |
| [`cron`](https://github.com/unop-sh/unop/tree/main/plugins/unop-cron) | Start on a schedule or when files change |
| [`connectors`](https://github.com/unop-sh/unop/tree/main/plugins/unop-connectors) | Connection packs for 46 known products: address, methods, paths, version header, and the name of the secret |
| [`vault`](https://github.com/unop-sh/unop/tree/main/plugins/unop-vault) | Secrets from HashiCorp Vault, KV version 2 |
| [`oauth-presets`](https://github.com/unop-sh/unop/tree/main/plugins/unop-oauth-presets) | Addresses of known providers for `unop oauth login --preset` |
| [`access`](https://github.com/unop-sh/unop/tree/main/plugins/unop-access) | Users with roles for the daemon and the hub, with tokens, OIDC, or a trusted proxy, and sessions that a person or an admin can end at once. Without it, there is one token |
| [`codeword`](https://github.com/unop-sh/unop/tree/main/plugins/unop-codeword) | One-time codewords |
| [`fido2`](https://github.com/unop-sh/unop/tree/main/plugins/unop-fido2) | The touch of a FIDO2 security key, with a signature |
| [`touchid`](https://github.com/unop-sh/unop/tree/main/plugins/unop-touchid) | Touch ID on a Mac |
| [`gates`](https://github.com/unop-sh/unop/tree/main/plugins/unop-gates) | Combine approval plugins: all, any, a quorum, a second method after a time limit, or a workflow that decides |
| [`opa`](https://github.com/unop-sh/unop/tree/main/plugins/unop-opa) | The decision of an Open Policy Agent server |
| [`cedar`](https://github.com/unop-sh/unop/tree/main/plugins/unop-cedar) | The decision of your Cedar policies |
| [`container`](https://github.com/unop-sh/unop/tree/main/plugins/unop-container) | Run the workflow code in Docker or Podman, without network and secrets: `unop run --isolate` |
| [`agentdir`](https://github.com/unop-sh/unop/tree/main/plugins/unop-agentdir) | Rules, skills, agents, commands, and hooks from `.agents`, `.claude`, `.codex`, or `.opencode` |
| [`sign`](https://github.com/unop-sh/unop/tree/main/plugins/unop-sign) | Signed receipts of runs |
| [`otel`](https://github.com/unop-sh/unop/tree/main/plugins/unop-otel) | OpenTelemetry traces |
| [`postgres`](https://github.com/unop-sh/unop/tree/main/plugins/unop-postgres) | One journal in Postgres, and workers on several computers. Without it, the journal is SQLite |
| [`hub`](https://github.com/unop-sh/unop/tree/main/plugins/unop-hub) | One console and one API for many servers |
| [`daemon`](https://github.com/unop-sh/unop/tree/main/plugins/unop-daemon) | HTTP API, web page, and webhooks for one or more workspaces, and a program for your laptop |
| [`studio`](https://github.com/unop-sh/unop/tree/main/plugins/unop-studio) | A graph of a workflow in the browser. It shows a dry run, and writes changes back to your files |
| [`tui`](https://github.com/unop-sh/unop/tree/main/plugins/unop-tui) | Live runs and approvals in the terminal |
| [`graphql`](https://github.com/unop-sh/unop/tree/main/plugins/unop-graphql) | Read-only GraphQL queries on runs and events |
| [`import`](https://github.com/unop-sh/unop/tree/main/plugins/unop-import) | Turn exports of n8n, Make, Zapier, Jira, and eight other products into workflows, and export a workflow to n8n, Step Functions, or GitHub Actions |
| [`site`](https://github.com/unop-sh/unop/tree/main/plugins/unop-site) | Static HTML and Markdown pages about the authority of each workflow |
| [`ui`](https://github.com/unop-sh/unop/tree/main/plugins/unop-ui) | The shared pages, styles, and browser scripts of the programs with pages |

[What was tested](https://github.com/unop-sh/unop/blob/main/plugins/README.md) · [Security](https://github.com/unop-sh/unop/blob/main/docs/security-model.md) · Apache 2.0
