# Official plugins

Each directory is an independent `unop-<name>` package and a member of the uv workspace. Vendor SDKs are permitted here and never in `core/`. All plugins are optional.

On PyPI, all 47 official plugins ship together in `unop-plugins` with optional extras matching each plugin name (without `unop-`), plus `ai` (all model runners) and `all`:

```bash
pip install "unop-plugins[studio]"
pip install "unop-plugins[import]"
pip install "unop-plugins[all]"
```

[bundle/pyproject.toml](../bundle/pyproject.toml) builds `unop-plugins` from these directories.

*Provides* lists the exact plugin IDs and CLI commands of each package. [Write a plugin](../docs/plugin-authoring.md#the-kernel-seams) explains how a workflow selects an ID. Any `unop-NAME` command can also be invoked as `unop NAME`.

## Models

Model runners, routing, agent harnesses, and workflow compilation.

| Package | Provides | Extra | Description |
| --- | --- | --- | --- |
| [`unop-openai`](unop-openai) | `runner:openai` | `openai` | OpenAI models via the official OpenAI Agents SDK |
| [`unop-anthropic`](unop-anthropic) | `runner:anthropic` | `anthropic` | Claude models via the official Anthropic SDK |
| [`unop-gemini`](unop-gemini) | `runner:gemini` | `gemini` | Google Gemini models via the official SDK, including Vertex AI |
| [`unop-xai`](unop-xai) | `runner:xai` | `xai` | xAI Grok models via the official SDK |
| [`unop-mistral`](unop-mistral) | `runner:mistral` | `mistral` | Mistral AI models via the official SDK |
| [`unop-cohere`](unop-cohere) | `runner:cohere`, `connection:cohere` | `cohere` | Cohere Command models with citations, embeddings, and rerank via the official SDK |
| [`unop-openai-compat`](unop-openai-compat) | `runner:openai-compat`, `connection:model-api` | `openai-compat` | Any OpenAI-compatible endpoint (Ollama, OpenRouter, vLLM, Groq, etc.), plus decisions, embeddings, rerank, responses, images, and audio |
| [`unop-router`](unop-router) | `runner:router` | `router` | Tiered model routing with fallback and daily spend caps |
| [`unop-acp`](unop-acp) | `runner:acp` | `acp` | Agent Client Protocol (ACP) harness runner with `unop` policy, approval, journal, and undo on tool calls |
| [`unop-eject`](unop-eject) | `unop-eject` | `eject` | Compile successful agent runs into deterministic rule-based workflows |

## Protocols

Connections, tools, event sinks, triggers, and SaaS connection packs.

| Package | Provides | Extra | Description |
| --- | --- | --- | --- |
| [`unop-ssh`](unop-ssh) | `connection:ssh` | `ssh` | Scoped remote SSH command execution with host-key verification and command allowlists |
| [`unop-k8s`](unop-k8s) | `connection:k8s` | `k8s` | Kubernetes API driver scoped by namespace, resource kind, and verb with `@wf.undo` support |
| [`unop-snmp`](unop-snmp) | `connection:snmp`, `trigger:snmp-trap` | `snmp` | SNMP v2c/v3 GET, WALK, SET, and trap triggers for network gear with OID prefix allowlists |
| [`unop-ldap`](unop-ldap) | `connection:ldap` | `ldap` | OpenLDAP and Active Directory directory search and guarded mutations over LDAPS/StartTLS with Base DN scoping |
| [`unop-syslog`](unop-syslog) | `trigger:syslog`, `events:syslog` | `syslog` | RFC 5424 syslog trigger and SIEM event sink over UDP, TCP, and TLS (Splunk, Sentinel, Graylog, rsyslog) |
| [`unop-sql`](unop-sql) | `connection:postgres`, `connection:mysql` | `sql` | Scoped PostgreSQL and MySQL/MariaDB read queries and transactional mutations |
| [`unop-s3`](unop-s3) | `connection:s3` | `s3` | S3-compatible object storage (AWS S3, Cloudflare R2, MinIO, Ceph, GCS) scoped to bucket and prefix with pure SigV4 |
| [`unop-vector`](unop-vector) | `connection:vector` | `vector` | Semantic vector search and knowledge collections backed by SQLite or PostgreSQL `pgvector` |
| [`unop-mail`](unop-mail) | `connection:smtp`, `events:smtp`, `connection:imap`, `trigger:imap`, `connection:pop3`, `trigger:pop3` | `mail` | Scoped SMTP sending, IMAP/POP3 reading, and inbox-driven workflow triggers |
| [`unop-queue`](unop-queue) | `connection:redis`, `trigger:redis`, `events:redis`, `connection:nats`, `trigger:nats`, `events:nats`, `connection:mqtt`, `trigger:mqtt`, `events:mqtt`, `connection:amqp`, `trigger:amqp`, `events:amqp`, `connection:kafka`, `trigger:kafka`, `events:kafka` | `queue` | Message broker connections, triggers, and event sinks for Redis Streams, NATS JetStream, MQTT, RabbitMQ (AMQP), and Kafka |
| [`unop-mcp`](unop-mcp) | `tools:mcp`, `trigger:mcp-events`, `events:mcp` | `mcp` | Model Context Protocol (MCP) tools, event triggers, and notifications over stdio and HTTP |
| [`unop-a2a`](unop-a2a) | `connection:a2a`, `unop-a2a-server` | `a2a` | Agent2Agent (A2A) client for delegating tasks to remote agents and server for exposing accepted workflows |
| [`unop-events`](unop-events) | `events:http`, `sink:http` | `events` | Stream run and audit events over HTTP webhooks to ntfy, Slack, Discord, or custom endpoints |
| [`unop-cron`](unop-cron) | `trigger:cron`, `trigger:watch` | `cron` | Schedule workflows on cron expressions or trigger runs on filesystem changes |
| [`unop-connectors`](unop-connectors) | `pack:airtable`, `pack:chroma`, `pack:cloudflare`, `pack:confluence`, `pack:datadog`, `pack:deepseek`, `pack:discord`, `pack:fireworks`, `pack:github`, `pack:gitlab`, `pack:gmail`, `pack:google-calendar`, `pack:google-drive`, `pack:google-sheets`, `pack:groq`, `pack:hubspot`, `pack:jira`, `pack:linear`, `pack:milvus`, `pack:minimax`, `pack:moonshot-kimi`, `pack:ms-graph`, `pack:notion`, `pack:okta`, `pack:ollama`, `pack:openrouter`, `pack:pagerduty`, `pack:pinecone`, `pack:qdrant`, `pack:quickbooks`, `pack:qwen-dashscope`, `pack:resend`, `pack:salesforce`, `pack:sendgrid`, `pack:servicenow`, `pack:shopify`, `pack:slack`, `pack:stripe`, `pack:teams`, `pack:together`, `pack:twilio`, `pack:vllm`, `pack:weaviate`, `pack:xero`, `pack:zendesk`, `pack:zhipu-glm`, `unop-connectors` | `connectors` | Declarative Connection Packs for 46 SaaS, cloud, vector DB, and AI APIs (base URLs, methods, paths, version headers, and secret refs) |

## Auth & Secrets

Secret providers, OAuth presets, and multi-user access control.

| Package | Provides | Extra | Description |
| --- | --- | --- | --- |
| [`unop-vault`](unop-vault) | `secret:vault` | `vault` | Fetch runtime secrets dynamically from HashiCorp Vault KV v2 |
| [`unop-oauth-presets`](unop-oauth-presets) | `oauth_presets:default` | `oauth-presets` | Built-in OAuth 2.0 endpoint presets for `unop oauth login --preset` |
| [`unop-access`](unop-access) | `access:users`, `access:sessions` | `access` | Role-based users, OIDC/trusted-proxy SSO (`sso` extra), and revocable session leases for daemon and hub |

## Approvals

Human and automated approval gates configured in operator policy.

| Package | Provides | Extra | Description |
| --- | --- | --- | --- |
| [`unop-codeword`](unop-codeword) | `approval:codeword` | `codeword` | One-time codeword confirmation gate for terminal and CLI approvals |
| [`unop-fido2`](unop-fido2) | `approval:fido2` | `fido2` | Hardware FIDO2/WebAuthn security-key touch approval with cryptographic signature |
| [`unop-touchid`](unop-touchid) | `approval:touchid` | `touchid` | Native macOS Touch ID biometric approval gate |
| [`unop-gates`](unop-gates) | `approval:compose` | `gates` | Composable approval policies: all-of, any-of, M-of-N distinct-principal quorum, escalation timers, or policy workflows |
| [`unop-opa`](unop-opa) | `approval:opa` | `opa` | Evaluate action approvals against an Open Policy Agent (OPA) server |
| [`unop-cedar`](unop-cedar) | `approval:cedar` | `cedar` | Evaluate action approvals using AWS Cedar authorization policies |

## Governance & Isolation

Execution isolation, agent directory conventions, signed receipts, and tracing.

| Package | Provides | Extra | Description |
| --- | --- | --- | --- |
| [`unop-container`](unop-container) | `executor:container` | `container` | Run workflow code inside a network-isolated Docker or rootless Podman container via `unop run --isolate` |
| [`unop-agentdir`](unop-agentdir) | `folder:agentdir` | `agentdir` | Load rules, skills, subagents, commands, and hooks from `.agents`, `.claude`, `.codex`, or `.opencode` folders |
| [`unop-sign`](unop-sign) | `events:sign`, `unop-sign` | `sign` | Generate and verify cryptographically signed execution receipts |
| [`unop-otel`](unop-otel) | `events:otel` | `otel` | Export structured workflow and step spans to OpenTelemetry collectors |

## Storage & Scale

Distributed journals, multi-worker execution, and fleet federation.

| Package | Provides | Extra | Description |
| --- | --- | --- | --- |
| [`unop-postgres`](unop-postgres) | `storage:postgres`, `unop-worker` | `postgres` | Shared PostgreSQL journal and distributed worker processes for multi-host execution |
| [`unop-hub`](unop-hub) | `unop-hub`, `unop-hub-node` | `hub` | Centralized fleet console, federated Hub-of-Hubs API, remote approvals, and global emergency stop across many servers |

## Surfaces & UI

Web interfaces, HTTP/GraphQL APIs, terminal dashboards, static docs, and workflow migration.

| Package | Provides | Extra | Description |
| --- | --- | --- | --- |
| [`unop-daemon`](unop-daemon) | `unop-daemon`, `unop-remote` | `daemon` | Multi-workspace HTTP API (OpenAPI 3.1), webhooks, Prometheus `/metrics`, web UI, and `unop-remote` laptop CLI |
| [`unop-studio`](unop-studio) | `ui:studio`, `unop-studio` | `studio` | Visual workflow graph editor, live dry-run viewer, and Plugins & Guardrails panel backed directly by your files |
| [`unop-tui`](unop-tui) | `unop-tui` | `tui` | Interactive terminal UI with live run logs, approvals, and inline workflow DAGs |
| [`unop-graphql`](unop-graphql) | `unop-graphql` | `graphql` | Read-only GraphQL query API over runs, steps, calls, and audit events |
| [`unop-import`](unop-import) | `unop-import` | `import` | Import workflows from 12 platforms (n8n, Make, Zapier, Jira, GitHub Actions, etc.) with secret scrubbing, and export back to n8n, ASL, GitHub Actions, or portable bundles |
| [`unop-site`](unop-site) | `unop-site` | `site` | Generate static HTML and Markdown runbook catalogs documenting workflow authority without executing code |
| [`unop-ui`](unop-ui) | Library | `ui` | Shared UI components, themes, and static web assets for `unop-daemon`, `unop-studio`, and `unop-hub` |
