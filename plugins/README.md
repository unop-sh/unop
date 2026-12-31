# Official plugins

Each directory is one independent `unop-<name>` package and a member of the uv workspace. Vendor SDKs are permitted here. They are not permitted in `core/`.
All packages are optional.

*Provides* has the exact plugin IDs and programs of a package. [Make a plugin](../docs/plugin-authoring.md#the-kernel-seams) shows how a file selects an ID. A program
`unop-NAME` also starts with `unop NAME`.

*Status* says what was tested. CI runs only the offline tests. Tests that need a real server, cluster, or container image skip there (`unop-ldap`, `unop-snmp`, `unop-sql`, `unop-k8s`,
`unop-container`, `unop-postgres`, `unop-s3`, `unop-vector`, `unop-queue`). The results with Docker or a live service are from local runs.

## Models

Runners that answer an agent call, and a way to use fewer calls.

| Package | Provides | Use | Status |
| --- | --- | --- | --- |
| [`unop-openai`](unop-openai) | `runner:openai` | Models with the OpenAI Agents SDK | Offline tests pass. No live test |
| [`unop-anthropic`](unop-anthropic) | `runner:anthropic` | Models with the Anthropic SDK | Offline tests pass. No live test |
| [`unop-gemini`](unop-gemini) | `runner:gemini` | Google Gemini with the official SDK, also on Vertex AI | Offline tests pass. No live test |
| [`unop-xai`](unop-xai) | `runner:xai` | Grok with the official SDK | Offline tests pass with a local gRPC server. No live test |
| [`unop-mistral`](unop-mistral) | `runner:mistral` | Models of Mistral AI with the official SDK | Offline tests pass. No live test |
| [`unop-cohere`](unop-cohere) | `runner:cohere`, `connection:cohere` | Command models with citations, and rerank and embed, with the official SDK | Offline tests pass. No live test |
| [`unop-openai-compat`](unop-openai-compat) | `runner:openai-compat`, `connection:model-api` | Each server with the OpenAI chat format, for example Ollama, OpenRouter, or vLLM. The connection has the other endpoints: decisions, embeddings, rerank, responses, images, and audio | Offline tests pass. Live: an image question, embeddings, rerank, responses, speech, and transcription pass through OpenRouter. Decisions and image generation: offline only. Live runs of the runner with an earlier version pass with Ollama (`qwen3:8b`) and four models through OpenRouter: `openai/gpt-6-luna`, `anthropic/claude-haiku-5.5`, `deepseek/deepseek-v4.1-flash`, `google/gemini-3.1-flash-lite` |
| [`unop-router`](unop-router) | `runner:router` | A cheap model first, a different one if needed, and a daily limit | Offline tests pass. No live test |
| [`unop-acp`](unop-acp) | `runner:acp` | An agent harness that speaks the Agent Client Protocol. Its `unop` tools go through policy, approval, journal, and undo. Its own actions do not: isolate it | Offline tests pass with a mock harness, also in Bubblewrap on Linux and with the official MCP client. No test with a real harness or in a container |
| [`unop-eject`](unop-eject) | `unop-eject` | Turn runs that succeeded into a workflow that answers from rules | Offline tests pass. No test with the runs of a live model |

## Protocols

Connections, tools, event sinks, and triggers.

| Package | Provides | Use | Status |
| --- | --- | --- | --- |
| [`unop-ssh`](unop-ssh) | `connection:ssh` | Restricted commands on a server | Offline tests pass. Live `uptime` on a Linux server passes. A real `openssh-server` in Docker passes: commands, unknown and changed host keys, blocked characters |
| [`unop-k8s`](unop-k8s) | `connection:k8s` | Kubernetes, with rules for namespace, kind, and verb | Offline tests pass. A real k3s cluster in Docker passes: changes, undo, wrong requests |
| [`unop-snmp`](unop-snmp) | `connection:snmp`, `trigger:snmp-trap` | Values of switches, routers, and power supplies, with rules for each OID, and runs from traps. SNMP version 3 and 2c | Offline tests pass, also with the examples of the RFCs. The real Net-SNMP programs on Linux pass: reads, a change with undo, and traps. No test with a switch or a router |
| [`unop-ldap`](unop-ldap) | `connection:ldap` | Users and groups in OpenLDAP and Active Directory, with rules for the base DN and the attributes, and with undo | Offline tests pass with a small directory over TLS. OpenLDAP and a Samba domain controller in Docker pass. No test with Windows Server |
| [`unop-syslog`](unop-syslog) | `trigger:syslog`, `events:syslog` | Start runs from syslog messages, and send events to Splunk, Sentinel, Graylog, or rsyslog, with RFC 5424 over UDP, TCP, and TLS | Offline tests pass with real sockets, also TLS. A real `rsyslogd` in Docker reads each field, and messages of `logger` start runs. No test with Splunk, Sentinel, or Graylog |
| [`unop-sql`](unop-sql) | `connection:postgres`, `connection:mysql` | Read-only queries, and changes in one transaction | Real PostgreSQL 16, MySQL 8.4, and MariaDB 11 in Docker pass. No test with TLS |
| [`unop-s3`](unop-s3) | `connection:s3` | Files in S3, R2, MinIO, Ceph, and Google Cloud Storage, with rules for bucket and prefix | Offline tests pass. A real MinIO server in Docker passes: all operations, difficult names, pages, and undo. No live test with AWS, R2, or Google |
| [`unop-vector`](unop-vector) | `connection:vector` | Search texts by meaning, with rules for each collection. SQLite, or PostgreSQL with pgvector | Offline tests pass with SQLite. PostgreSQL 16 with pgvector in Docker passes |
| [`unop-mail`](unop-mail) | `connection:smtp`, `events:smtp`, `connection:imap`, `trigger:imap`, `connection:pop3`, `trigger:pop3` | Send mail to permitted addresses, read mail, and start runs from new mail | Offline tests pass with local TLS servers. Sending and reading with IMAP pass with a mail server in Docker. No test with a mail provider, and none of POP3 or the triggers with that server |
| [`unop-queue`](unop-queue) | `connection:redis`, `trigger:redis`, `events:redis`, `connection:nats`, `trigger:nats`, `events:nats`, `connection:mqtt`, `trigger:mqtt`, `events:mqtt`, `connection:amqp`, `trigger:amqp`, `events:amqp`, `connection:kafka`, `trigger:kafka`, `events:kafka` | Send and read messages, start runs from them, and publish events, with Redis Streams, NATS, MQTT, RabbitMQ, and Kafka | Offline tests pass. Real servers in Docker pass: Redis 7, NATS 2 with JetStream, Mosquitto 2, RabbitMQ 3, and Kafka. TLS passes with local test servers only |
| [`unop-mcp`](unop-mcp) | `tools:mcp`, `trigger:mcp-events`, `events:mcp` | Tools of MCP servers, runs from their notifications, and events to them | Offline tests pass with local MCP servers over stdio and HTTP, for protocol 2026-07-28 and 2025-11-25. A live run with `qwen3:8b` passes for a text output. With a structured output, that model did not call the tool. No test with a third-party server |
| [`unop-a2a`](unop-a2a) | `connection:a2a`, `unop-a2a-server` | Tasks for remote agents, and accepted workflows as an agent, with the Agent2Agent protocol | A2A 0.1 only (`agent.json`, `tasks/send`). Offline tests pass with a mock agent and with the client against the server. No test with a third-party agent |
| [`unop-events`](unop-events) | `events:http`, `sink:http` | Send events to ntfy, Slack, Discord, or a REST service. `sink:http` is a second name | Offline tests pass with a mock server. A real `ntfy` server in Docker passes, over TLS. No live test with Slack or Discord |
| [`unop-cron`](unop-cron) | `trigger:cron`, `trigger:watch` | Start on a schedule or when files change | Offline tests pass |
| [`unop-connectors`](unop-connectors) | `pack:airtable`, `pack:chroma`, `pack:cloudflare`, `pack:confluence`, `pack:datadog`, `pack:deepseek`, `pack:discord`, `pack:fireworks`, `pack:github`, `pack:gitlab`, `pack:gmail`, `pack:google-calendar`, `pack:google-drive`, `pack:google-sheets`, `pack:groq`, `pack:hubspot`, `pack:jira`, `pack:linear`, `pack:milvus`, `pack:minimax`, `pack:moonshot-kimi`, `pack:ms-graph`, `pack:notion`, `pack:okta`, `pack:ollama`, `pack:openrouter`, `pack:pagerduty`, `pack:pinecone`, `pack:qdrant`, `pack:quickbooks`, `pack:qwen-dashscope`, `pack:resend`, `pack:salesforce`, `pack:sendgrid`, `pack:servicenow`, `pack:shopify`, `pack:slack`, `pack:stripe`, `pack:teams`, `pack:together`, `pack:twilio`, `pack:vllm`, `pack:weaviate`, `pack:xero`, `pack:zendesk`, `pack:zhipu-glm`, `unop-connectors` | Connection packs for 46 known products: address, methods, paths, version header, and the name of the secret | Offline tests pass. No request to the products |

## Auth & Secrets

Where a secret comes from, and who can sign in.

| Package | Provides | Use | Status |
| --- | --- | --- | --- |
| [`unop-vault`](unop-vault) | `secret:vault` | Secrets from HashiCorp Vault, KV version 2 | Offline tests pass with a mock Vault. A real HashiCorp Vault (KV version 2, development mode) in Docker passes, over TLS |
| [`unop-oauth-presets`](unop-oauth-presets) | `oauth_presets:default` | Addresses of known providers for `unop oauth login --preset` | Offline tests pass. No live login |
| [`unop-access`](unop-access) | `access:users`, `access:sessions` | Users with roles for the daemon and the hub, with tokens, OIDC, or a trusted proxy, and sessions that a person or an admin can end at once. Without it, there is one token | OIDC and trusted-proxy sign-in with the extra `sso`. Offline tests pass with a mock identity provider that signs real tokens. No test with Okta, Entra ID, Keycloak, or a different real provider |

## Approvals

Who or what approves an action. Only the operator policy selects one.

| Package | Provides | Use | Status |
| --- | --- | --- | --- |
| [`unop-codeword`](unop-codeword) | `approval:codeword` | One-time codewords | Offline tests pass. A command-line run passes |
| [`unop-fido2`](unop-fido2) | `approval:fido2` | The touch of a FIDO2 security key, with a signature | Offline tests pass with real OpenSSH 9.9 on Linux and a software copy of a key, also a run in a pseudo-terminal. No test with a real security key or on Windows |
| [`unop-touchid`](unop-touchid) | `approval:touchid` | Touch ID on a Mac | Offline tests pass on Linux. There, a real run waits with exit code 75 and says why. The Swift helper passes a type check on macOS 27. No test with the real prompt |
| [`unop-gates`](unop-gates) | `approval:compose` | Combine approval plugins: all, any, a quorum, a second method after a time limit, or a workflow that decides | Offline tests pass with fake drivers and real command-line runs, on Linux. No test with a security key or Touch ID |
| [`unop-opa`](unop-opa) | `approval:opa` | The decision of an Open Policy Agent server | Offline tests pass. A real OPA server in Docker passes |
| [`unop-cedar`](unop-cedar) | `approval:cedar` | The decision of your Cedar policies | Offline tests pass with the real Cedar engine |

## Governance & Isolation

Limits for the code, instructions for the agent, and evidence of a run.

| Package | Provides | Use | Status |
| --- | --- | --- | --- |
| [`unop-container`](unop-container) | `executor:container` | Run the workflow code in Docker or Podman, without network and secrets: `unop run --isolate` | Tests pass with Docker and rootless Podman on Linux. No test with Docker Desktop |
| [`unop-agentdir`](unop-agentdir) | `folder:agentdir` | Rules, skills, agents, commands, and hooks from `.agents`, `.claude`, `.codex`, or `.opencode` | Offline tests pass |
| [`unop-sign`](unop-sign) | `events:sign`, `unop-sign` | Signed receipts of runs | Offline tests pass. No test with Sigstore or a KMS |
| [`unop-otel`](unop-otel) | `events:otel` | OpenTelemetry traces | Offline tests pass. A real Jaeger in Docker passes |

## Storage & Scale

More than one computer.

| Package | Provides | Use | Status |
| --- | --- | --- | --- |
| [`unop-postgres`](unop-postgres) | `storage:postgres`, `unop-worker` | One journal in Postgres, and workers on several computers. Without it, the journal is SQLite | Offline tests pass. With PostgreSQL 16 in Docker on Linux: three workers did 24 jobs one time each, a second worker continued the runs of a killed worker, a job is free only after the end of its lease, and the crash tests of the core pass. No test between computers, with TLS, or with a managed database |
| [`unop-hub`](unop-hub) | `unop-hub`, `unop-hub-node` | One console and one API for many servers | Offline tests pass, with direct and outbound nodes, TLS, mTLS, roles, and a queue that survives a crash. The page is tested in headless Chrome. Two nodes without a port pass behind the TLS proxy Caddy in Docker |

## Surfaces & UI

Pages, APIs, a terminal view, and a program that moves workflows in and out.

| Package | Provides | Use | Status |
| --- | --- | --- | --- |
| [`unop-daemon`](unop-daemon) | `unop-daemon`, `unop-remote` | HTTP API, web page, and webhooks for one or more workspaces, and a program for your laptop | Offline tests pass, also TLS, mTLS, roles, and `unop-remote` with a daemon and a hub on one computer. The page is tested in headless Chrome |
| [`unop-studio`](unop-studio) | `ui:studio`, `unop-studio` | A graph of a workflow in the browser. It shows a dry run, and writes changes back to your files | Offline tests pass. The page is tested in headless Chrome with the real server and real files |
| [`unop-tui`](unop-tui) | `unop-tui` | Live runs and approvals in the terminal | Offline tests pass, also in a pseudo-terminal on macOS and Linux |
| [`unop-graphql`](unop-graphql) | `unop-graphql` | Read-only GraphQL queries on runs and events | Offline tests pass |
| [`unop-import`](unop-import) | `unop-import` | Turn exports of n8n, Make, Zapier, Jira, and eight other products into workflows, and export a workflow to n8n, Step Functions, or GitHub Actions | Offline tests pass for the twelve formats. 251 real n8n workflows pass `unop check` and a dry run, and no node was lost: 63 % of the nodes need work by a person. An exported workflow ran in the real n8n with the same requests. The files for Step Functions and GitHub Actions pass a validator, but did not run there. The other formats were tested with sample files only |
| [`unop-site`](unop-site) | `unop-site` | Static HTML and Markdown pages about the authority of each workflow | Offline tests pass. The pages were tested by hand in a browser |
| [`unop-ui`](unop-ui) | Library | The shared pages, styles, and browser scripts of the programs with pages | Offline tests pass. The pages of the daemon and the hub are tested in headless Chrome |
