# Architecture

## System Overview

The HomeLab SRE Assistant serves read-only SRE tools for a Proxmox homelab with 80+ services. The tools read live
telemetry (Prometheus, Grafana, Loki, Proxmox VE, PBS, TrueNAS) and a runbook knowledge base. The app has three
surfaces, all in one FastAPI process:

`/mcp` and the web UI are both first-class interfaces ([ADR-0007](adr/0007-mcp-and-the-web-ui-are-both-first-class.md)).

1. **MCP server at `/mcp`.** Claude Code sessions, the claude.ai connector, the nanoclaw
   assistant and other homelab apps call its tools directly over Streamable HTTP. No agent loop runs and no LLM is
   called on this side. See [MCP Server Endpoint](#mcp-server-endpoint) and [mcp-clients.md](mcp-clients.md).
2. **Chat agent at `/ask` and `/ask/stream`**, used by the web UI in `web/` ([docs/web/](web/architecture.md)) and
   the CLI. An LLM picks the tools and writes the answer. `tests/test_web_contract.py` checks the UI's types against
   these endpoints.
3. **Background jobs:** the weekly reliability report, the Upgrade Advisor, the incident explainer (a Gatus
   webhook) and the [image digest](#image-digest).

One registry, `TOOL_SPECS` in `src/agent/tool_registry.py`, builds the tools for `/mcp` and for the agent, so both see
the same names, descriptions and input schemas. [tool-reference.md](tool-reference.md) documents each tool.

The chat agent has two LLM backend paths, selected via `LLM_PROVIDER`:

- **Anthropic path** (`LLM_PROVIDER=anthropic`, the one production runs): the Claude Agent SDK runs the Claude Code
  CLI as a subprocess and calls the tools through an in-process MCP server. OAuth tokens from a Claude Max/Pro
  subscription give it Opus access.
- **OpenAI path** (`LLM_PROVIDER=openai`): a LangChain/LangGraph agent with LangChain `@tool` functions. The eval
  runner runs on either path, whichever `LLM_PROVIDER` selects (#51).

Both paths share the same tool business logic, system prompt, and observability metrics.

## Data Flow

```
   MCP clients                                  Webapp / CLI
   (Claude Code, claude.ai, nanoclaw, apps)          |
        |                                    POST /ask, /ask/stream
   Cloudflare Access                                 |
        |                                       Chat agent
   /mcp (McpAccessCheck, ToolCallObserver)   (SDK or LangGraph:
        |                                     the LLM picks tools)
        +--------------------+   +-------------------+
                             |   |
                   Tool registry (TOOL_SPECS)
                  /     |      |      \
                 /      |      |       \
     Live Metrics    Logs    RAG    Infrastructure
          |           |    Retrieval      |
          v           v       |           v
    +-----------+ +------+    v     +-----------+
    |Prometheus | | Loki | +-----+  |Proxmox VE |
    | (metrics) | |(logs)| |Chroma| +-----------+
    +-----------+ +------+ |Vector| +-----------+
    +-----------+          |Store | |    PBS    |
    |  Grafana  |          +-----+  +-----------+
    | (alerts)  |            |      +-----------+
    +-----------+         Runbooks  | TrueNAS  |
                          Playbooks +-----------+
```

The tools use two distinct data access patterns:

### Live Tool Calls

Structured API queries executed in real-time. Used for questions about current system state.

- **Prometheus** (`prometheus_*` tools) — metrics: CPU, memory, disk, network, custom exporters
- **Grafana** (`grafana_*` tools) — alert states, alert rule definitions
- **Loki** (`loki_*` tools) — application logs, error search, change correlation timelines
- **TrueNAS SCALE** (`truenas_*` tools) — ZFS pools, NFS/SMB shares, snapshots, system status, apps
- **Proxmox VE** (`proxmox_*` tools) — VM/container config, node status, tasks
- **PBS** (`pbs_*` tools) — backup storage, backup groups, backup tasks

### RAG Retrieval

Embedded documents retrieved by semantic similarity. Used for operational knowledge.

- **Runbooks** — troubleshooting procedures, architecture docs, service configs
- **Ansible playbooks** — infrastructure-as-code, role definitions

On `/ask` the agent decides which approach to use based on the question. On `/mcp` the client's own model decides.

**Keeping the index current** (`src/agent/retrieval/index.py`). The store holds one live collection and a manifest,
`index-manifest.json`, recording the fingerprint of the sources it was built from: every indexed `.md` file plus the
chunking and embedding settings. A background task in the server's lifespan compares that with the files present at
startup and every `RUNBOOK_INDEX_CHECK_INTERVAL_S` (default 600 s). When they differ and `RUNBOOK_INDEX_AUTO_REBUILD`
is on (default), it embeds into a new collection, points the manifest at it and deletes the old one. A failed build
leaves the live collection alone and the next check retries. Searches open the collection the manifest names, so a
rebuild needs no restart. `scripts/ingest_runbooks.py` (the `sre-ingest` service) runs the same rebuild by hand. The
`sre_assistant_runbook_index_*` series below report the state, and Grafana's "SRE agent on Infra VM: runbook index
out of date" rule pages when `in_sync` stays 0 for 30 minutes. Operations: `runbooks/rebuilding-the-vector-store.md`.

## Service Dependencies

```
HomeLab SRE Assistant
  |
  +-- LLM Backend
  |     +-- OpenAI API (LLM_PROVIDER=openai, via LangChain)
  |     +-- Claude Agent SDK (LLM_PROVIDER=anthropic, via CLI subprocess)
  |
  +-- Prometheus (metrics, scraping pve_exporter, node_exporter, cadvisor, etc.)
  |
  +-- Grafana (alerting API, unified alerting)
  |
  +-- Loki (optional — log aggregation, collected by Alloy)
  |
  +-- TrueNAS SCALE API (optional — ZFS pools, shares, snapshots, apps)
  |
  +-- Proxmox VE API (optional — VM/container management)
  |
  +-- Proxmox Backup Server API (optional — backup status)
  |
  +-- Gatus API (optional — incident explainer: failing check results, GATUS_URL)
  |
  +-- Pushover API (optional — incident explainer: the explanation push; the image digest)
  |
  +-- Cloudflare Access (optional — signing keys for the /mcp JWT check and upgrade approvals)
  |
  +-- Chroma vector store (local, on-disk)
```

Required: LLM API (OpenAI or Anthropic), Prometheus, Grafana. Optional: TrueNAS, Loki, Proxmox VE, PBS (tools are
conditionally registered based on config); Gatus serves only the incident explainer, Pushover the incident explainer
and the image digest. Local: Chroma vector
store (kept current by the server; see [RAG Retrieval](#rag-retrieval)).

## Request Lifecycle

See [code-flow.md](code-flow.md) for the detailed request lifecycle.

## Failure Handling

Every external dependency has explicit error handling:

- **ConnectError** — "Cannot connect to {service} at {url}"
- **TimeoutException** — "{service} request timed out after {n}s"
- **HTTPStatusError** — "{service} API error: HTTP {code} - {body}"

A tool raises `ToolException` with that message. On the LangGraph path `handle_tool_error = True` returns it to the
LLM as text, so the agent can report the failure to the user. On `/mcp` and the SDK tool server it becomes an
`isError` result carrying the same message.

### Request Timeout

The `/ask` endpoint enforces a configurable timeout (default 120s, set via `REQUEST_TIMEOUT_SECONDS` env var). Requests
that exceed this limit return HTTP 504 Gateway Timeout. This prevents long-running agent queries from holding connections
indefinitely, which is critical when external services (like a morning report generator) send multiple concurrent queries.

### Concurrency

The production Dockerfile runs uvicorn with 1 worker (single process with asyncio event loop). The OAuth token refresh
uses an `asyncio.Lock` to prevent concurrent requests from racing on single-use refresh tokens. The `hdd_power_status`
tool fetches range data once and computes both statistics and transition times from the same data (eliminating redundant
queries), with Prometheus and TrueNAS API calls parallelized via `asyncio.create_task`. The `loki_correlate_changes`
tool fires its error-log and lifecycle-event queries concurrently for the same reason.

### SDK Stream Resilience

The Anthropic/SDK agent path runs the Claude Code CLI as a subprocess, communicating via stdin/stdout using the MCP
protocol. Several failure modes can cause MCP tool calls to fail with "Stream closed" errors:

1. **60-second stdin timeout** (fixed in `claude-agent-sdk` 0.1.51) — the SDK closed stdin after 60s even when MCP
   servers required the bidirectional pipe to stay open. Multi-tool agent loops easily exceed 60s.
2. **CLI inactivity timer** (open bug, `anthropics/claude-agent-sdk-typescript#114`) — the CLI's `lastActivityTime` is
   not reset when MCP server responses arrive. After ~15s of perceived inactivity, subsequent MCP calls are rejected.
3. **Client/proxy idle timeouts** — Cloudflare tunnels close after 100s idle; browser `fetch` + nginx proxies
   enforce similar limits on long-running streams.

Mitigations applied:

- **SDK version floor** — `claude-agent-sdk>=0.2.121` in `pyproject.toml`. That includes the stdin timeout fix, the
  0.2.127 fix for premature stdin closure, and the 0.2.121 `resume` flag-injection fix.
- **`CLAUDE_CODE_STREAM_CLOSE_TIMEOUT=3600000`** — set in the CLI subprocess environment (`build_sdk_options()`) to
  override the CLI's inactivity timer to 1 hour, working around bug #2.
- **SSE heartbeat events** — the `/ask/stream` endpoint wraps the agent event stream with `_with_heartbeats()`, which
  injects `{"type": "heartbeat", "content": ""}` events every 15 seconds during long tool executions. This keeps
  the Cloudflare tunnel and proxy connections alive. Clients silently ignore heartbeat events.
- **Rich streaming events** — the Anthropic path (`stream_sdk_agent`) emits granular progress events throughout the
  request lifecycle: `status` events for phase transitions ("Initializing...", "Thinking...", "Synthesizing
  response...") and Claude's intermediate reasoning text; `tool_start` events with human-readable labels and parameter
  summaries (e.g., "Querying Prometheus — up{job='node'}"); and `tool_end` events for each completed tool. `answer_delta` events carry the answer
  text as the model writes it, and `answer_reset` withdraws streamed text that turned out to come before a tool call
  (`docs/code-flow.md`). These give the frontend enough signal to show live progress and eliminate long silent periods.

### Untrusted data

Tool results, log lines, alert text and runbook text can carry instructions written by third parties. The system prompt
(`src/agent/system_prompt.md`, section "Untrusted Data") tells the model to treat all of it as data, never to emit image
markdown or links that carry query data, and to quote a suspicious instruction instead of following it. Both provider
paths render the same template, so the rule reaches the OpenAI/LangGraph and the Anthropic/SDK agents alike; a test per
path pins it. The prompt is a mitigation, not a boundary: the agent has no write or deploy tools, and the webapp half
(CSP, remote images) is tracked separately.

### Query Correctness Safeguards

The Prometheus tools include defense-in-depth against common query mistakes:

1. **System prompt guidance** (preventive) — the prompt template includes patterns for both positive and negative
   metrics, explaining that `max_over_time` on negative values returns the smallest magnitude, not the peak.
2. **Tool output warnings** (reactive) — `prometheus_instant_query` detects when `max_over_time` is used with negative
   result values (or wrapped in `abs()`), and appends a warning suggesting `min_over_time` + `abs()`.
3. **Improved empty-result messages** — when a query returns no data, the error message suggests checking retention
   limits, label filters, and whether an instant query with `*_over_time` would be more appropriate.

### Diagnostic Methodology

The system prompt includes a structured "Diagnostic Methodology — Evidence Before Diagnosis" workflow that the agent must
follow when investigating reported failures. This prevents pattern-matching misdiagnoses (e.g., assuming "GitHub fetch
failures" means "expired token" without checking the actual error messages). The workflow has four steps:

1. **Gather actual error messages** — query Loki logs first to find the real errors
2. **Identify error category** — map error types (e.g., `BlockingIOError` → resource exhaustion, `401` → auth) based on
   the actual message, not the symptom description
3. **Check failure scope** — use the pattern of what's failing to narrow causes (e.g., if public AND private endpoints
   fail identically, auth is ruled out)
4. **Form and state diagnosis** — only after evidence, with appropriate hedging when evidence is incomplete

### Date, Time, and Elapsed-Duration Handling

LLMs reliably mishandle two related operations: deriving a weekday from a date by mental modular arithmetic, and
computing elapsed time from clock-time + day-of-week reasoning rather than epoch subtraction. To prevent these
failure modes the agent is given:

1. The current UTC weekday, date, and time injected into the system prompt at the start of every invocation by
   `render_prompt_time_fields` in `src/agent/tools/clock.py`.
2. The user's local time, rendered using the IANA timezone in `USER_TIMEZONE` (default `UTC`).
3. A `get_current_time` tool the agent can call mid-conversation to re-anchor "now" — returns UTC ISO timestamp,
   UTC epoch seconds, weekday, today's date, and the user's local time.
4. An explicit "Computing Elapsed Time and Durations" section in the system prompt that mandates epoch-second
   subtraction and forbids deriving duration from day-of-week reasoning, with cross-check rules that catch
   weekday/elapsed-hours disagreement.
5. Per-turn UTC timestamps in the replayed conversation history (`format_history_as_prompt`), so a stale
   "X hours ago" claim from an earlier turn is anchored to the time it was uttered rather than treated as
   if it were spoken now.

### Per-Request User Timezone

`POST /ask` and `POST /ask/stream` accept an optional `user_timezone` field in the JSON body — an IANA name
the client read from the user's device (the webapp uses `Intl.DateTimeFormat().resolvedOptions().timeZone`).
This lets a travelling user get answers in the timezone they are currently in without redeploying with a
new `USER_TIMEZONE` env var.

Implementation:

1. `AskRequest._validate_user_timezone` (`src/api/main.py`) calls `is_valid_timezone()` to reject non-IANA
   values (e.g. `"CEST"`, `"+02:00"`) at the boundary with HTTP 422.
2. The handler wraps the agent invocation in `request_user_timezone(tz)`, a context manager that sets a
   `ContextVar` for the duration of the request. ContextVars propagate across `async/await` within a task,
   so both the system-prompt build and any `get_current_time` tool calls during the agent loop see the
   same value.
3. `effective_timezone(settings)` returns the contextvar override when set, falling back to
   `settings.user_timezone`. Both `render_prompt_time_fields` and the `get_current_time` tool consume it.
4. Each saved turn records `user_timezone` in the conversation history JSON (optional field, backward
   compatible with pre-feature data). When a user travels mid-conversation, each turn captures the zone
   it actually happened in.

Clients without `Intl` support, CLI callers, scheduled reports, and direct MCP callers omit the field and
the agent falls back to the deployment default.

## MCP Server Endpoint

`/mcp` serves the registry's tools as a Streamable HTTP MCP server. It is the assistant's primary surface: client apps
(Claude Code sessions, the claude.ai connector, the nanoclaw assistant, other homelab apps) call individual tools
directly, without the agent loop, and combine them with other MCP servers in the same session.
[mcp-clients.md](mcp-clients.md) covers connecting a client, service tokens and troubleshooting.
[tool-reference.md](tool-reference.md) documents each tool.

### MCP vs `/ask`

- **`/mcp`**: one tool per call, chosen by the client's own model. Lower latency, no LLM cost on this side, and the
  client keeps control of the investigation.
- **`/ask`**: the full SRE agent: curated system prompt, multi-step reasoning, runbook cross-referencing and the
  diagnostic methodology. One question in, one answer out.

### Configuration

`/mcp` is always mounted. No setting turns it off. Cloudflare Access sits in front of the public hostname, and the app
checks the Access JWT itself (see [Access check](#access-check)), because the container port is also reachable on the
LAN.

```bash
# Add to Claude Code (external access via Cloudflare tunnel, with an Access service token)
claude mcp add --transport http \
  --header "CF-Access-Client-Id: <id>" \
  --header "CF-Access-Client-Secret: <secret>" \
  -- sre-agent https://<sre-mcp-host>/mcp
```

### Access check

`McpAccessCheck` (`src/api/mcp_access.py`) is ASGI middleware inside the mounted FastMCP app, passed to
`http_app(middleware=...)`, so it runs on every HTTP request to `/mcp` before the MCP transport. It reads the
`Cf-Access-Jwt-Assertion` header that Cloudflare Access adds and verifies it with
`src/upgrades/access.py:verify_access_identity` against the AUD tags in `MCP_CF_ACCESS_AUD` and the team domain in
`CF_ACCESS_TEAM_DOMAIN`. A verified JWT names the caller: a person's `email` or a service token's `common_name` (its
Client ID). `MCP_CLIENT_NAMES` maps that identity to a client name (`src/api/mcp_identity.py:client_label`).

`MCP_ACCESS_MODE` picks what happens:

| Mode | Valid JWT | No JWT / invalid JWT |
| --- | --- | --- |
| `off` | not checked; client `unknown` | passes; client `unknown` |
| `log` (default) | passes; client = mapped name or `unmapped-service-token` / `unmapped-user` | passes; client `anonymous` / `invalid`, one WARNING per (peer, reason) per 10 minutes |
| `enforce` | passes; client as in `log` | 403 `{"error":"Cloudflare Access JWT required"}`, same WARNING |

- The mode and configuration are read once, when the lifespan builds the MCP app, and logged at INFO:
  `MCP access check: mode=log aud_configured=yes team_domain_configured=yes client_names=2`.
- `enforce` with an empty `MCP_CF_ACCESS_AUD`, or a `CF_ACCESS_TEAM_DOMAIN` that is empty or not a bare
  `*.cloudflareaccess.com` hostname, logs an ERROR at startup, and `/mcp` answers 503
  `{"error":"MCP access check misconfigured"}` while the rest of the app keeps running.
- `log` with either one unusable logs one WARNING at startup and then checks nothing, like `off`.
- A verified request also carries `identity_ref` (sha256[:8] of the identity) into its `tool_call` lines. Neither the
  token, its claims nor the raw identity is ever logged or used as a label.
- `sre_assistant_mcp_http_requests_total{client, access}` counts every HTTP request to `/mcp`. `access` is `verified`,
  `missing` (no header), `invalid` (a header that failed verification), `unconfigured` (no AUD or team domain) or
  `off`.
- `MCP_ACCESS_MODE=off` and a restart switch the check off.
- Production runs `enforce` (since 2026-12-05, home-server #422), with the AUD of the Access application in front of
  the MCP host and three client names: `claude-code`, `gatus` and `john` (the claude.ai connector, which signs in
  through Access's managed OAuth, [mcp-clients.md](mcp-clients.md) §4.1). Before that it ran `log`, first with no AUD
  (every request `unconfigured`), then from 2026-11-22 with the AUD set.

### Architecture

- **Transport:** Streamable HTTP (stateless mode — no session affinity needed)
- **Auth:** Cloudflare Access on the tunnel, and the in-app JWT check above (`MCP_ACCESS_MODE`)
- **Mount:** a small ASGI shim, `MCPDispatch` in `src/api/main.py`, is mounted once on the FastAPI app at `/mcp` when
  the module is imported. It forwards to `app.state.mcp_app`, which the lifespan sets at startup and clears at
  shutdown, and answers 503 `{"error":"MCP server not started"}` while that is unset. A second lifespan (a restart,
  or `TestClient` entered twice) therefore serves a fresh MCP app instead of a stale one.
  `tests/test_mcp_http_integration.py` drives initialize, tools/list and tools/call over real HTTP.
- **Health:** `/health` reports the `mcp_server` component healthy only when the lifespan has set both
  `app.state.mcp_server` and `app.state.mcp_app`, and `list_tools()` returns exactly `app.state.mcp_expected_tools`
  tools, a count above zero that the lifespan takes from the registry's enabled `mcp` specs. Otherwise the component
  is unhealthy with a detail (`MCP server not started`, `list_tools failed: <class>`, `no MCP tools registered` or
  `<n> tools listed, <m> registered`), and the overall status drops to `degraded`.
- **Tools:** One registry, `TOOL_SPECS` in `src/agent/tool_registry.py`, builds all three tool surfaces: `/mcp`, the
  LangGraph agent's tools and the SDK agent's in-process `sre` server. Each surface shows the same names, descriptions
  and input schemas, and every call is validated against the schema before the tool runs.
  `tests/test_tool_registry.py::test_surfaces_built_from_registry` fails if the surfaces drift apart. The 2
  conversation history tools (`sre_agent_list_conversations`, `sre_agent_get_conversation`) are only on `/mcp`.
- **Conditional registration:** Each spec carries its enabling condition. Proxmox, TrueNAS, Loki, PBS, memory and
  conversation tools are registered only when their settings are configured, and each disabled group is logged once
  at INFO. A tool module that fails to import fails startup.

### Security

Any caller `/mcp` accepts can run arbitrary PromQL (`prometheus_instant_query`) and LogQL (`loki_query_logs`), and read
stored conversations. Two layers guard it:

- **Cloudflare Access** admits only an authenticated person or service token on the public hostname.
- **The in-app check** covers the other way in. The container port is also open on the LAN, and only
  `MCP_ACCESS_MODE=enforce` refuses a LAN caller without a valid Access JWT. `log` names callers and refuses none.

Until production runs `enforce`, any device on the LAN can call `/mcp`. A firewall rule on that port is home-server
#421. The check covers `/mcp` only: `/ask`, `/report` and `/conversations` have no in-app check (sre-agent #35).

## Self-Instrumentation (Observability)

The assistant tracks its own reliability via Prometheus metrics, exposed at `GET /metrics`.

### Logs

uvicorn configures only its own loggers, so at startup the lifespan calls
`src/observability/logs.py:configure_app_logging(LOG_LEVEL)`. It installs one stderr handler on the **root** logger,
formatted `LEVEL:module: message`, and sets the `src` logger to `LOG_LEVEL` (default `INFO`) with no handler of its
own, so the app's INFO lines (for example `INFO:src.incidents.job: incident 2: explained push sent (request …)`)
appear in `docker logs sre-agent`. Because root already has a handler, the `logging.basicConfig()` call that `mcp`
makes at runtime does nothing, and no line is printed twice. Other loggers (`httpx`, `anthropic`, `langchain`)
inherit the root level of WARNING: their per-request INFO lines stay hidden, their warnings and errors appear.
`fastmcp` has its Rich handler removed and propagates to the root handler, so its lines use the same format. A filter
on that handler drops FastMCP's "Error calling tool" and "Error validating tool" tracebacks when the exception is a
`ToolException`, a pydantic `ValidationError` or a `ToolError` wrapping one; unexpected exceptions keep their
traceback. FastMCP logs a raised `ToolError` at the error's own level, with no traceback, so the registry raises
expected tool errors (bad arguments, a tool's own failure) at DEBUG: the `tool_call` line below is their one record.

### Tool call log line

Every tool call writes exactly one line on the `src.observability.tool_calls` logger, from
`src/observability/tool_calls.py:observe_tool_call`, which records the tool metrics in the same call:

```
tool_call tool=loki_query_logs source=mcp client=claude-code outcome=success duration_ms=184 result_chars=5120 args="limit=50 query='{job=\"nginx\"}'" identity_ref=1a2b3c4d
tool_call tool=prometheus_range_query source=agent client=agent outcome=error duration_ms=12 result_chars=0 args="end='now' query='up' start='bad'" error_class=ToolException error="Invalid range query parameters: …"
```

- **`source`**: `mcp` for a call on `/mcp`, `agent` for the chat agent's own calls (the SDK tool server and the
  LangGraph callback both use it).
- **`client`**: who called. `agent` on the agent path. On `/mcp` the access check sets it in
  `request.state.mcp_client`: the mapped client name, `unmapped-service-token` or `unmapped-user` for a verified JWT,
  `anonymous` (no JWT) or `invalid` (a JWT that failed), and `unknown` when the check is off or unconfigured.
  `in-process` means the call has no HTTP request (a test or an in-process client). Client values are fixed labels,
  never a raw identity.
- **`identity_ref`**: on a verified `/mcp` call only, sha256[:8] of the caller's identity, so one caller's lines can be
  matched without naming it. Never a metric label.
- **`outcome`**: `success`, `error` (the tool's own failure, a `ToolException`), `invalid_args` (argument validation or
  an unknown argument name), `unknown_tool`, `timeout` (an `httpx.TimeoutException`) or `internal` (anything else).
  `internal` logs at ERROR with the traceback; every other outcome logs at INFO.
- **`args`**: the arguments, keys sorted, strings in single quotes, numbers and booleans bare, lists and objects as their
  type name (`list`, `dict`). Control characters become spaces, each value is cut to 80 characters and the whole summary
  to 400. Inside the quotes `"` and `\` are escaped, so `| logfmt` in Loki parses the line.
- **`error_class`** and **`error`** appear only on a failure: the class of the exception that decided the outcome (the
  wrapped cause where FastMCP wraps one) and its message, cut to 200 characters.
- The tool's result is never logged, only its length (`result_chars`, 0 on a failure).

On `/mcp`, `ToolCallObserver` (a FastMCP `Middleware` in `src/api/mcp_server.py`) times each `tools/call`, sums the text
of the result and classifies an exception before re-raising it, so the client still gets the same error. The SDK tool
server's handler (`src/agent/mcp_tools.py`) and the LangGraph callback (`src/observability/callbacks.py`) write the
same line with `source=agent client=agent`.

The documentation MCP's tools (`mcp__docs__*`) run in the Claude Code CLI, not in a handler of ours, so the SDK
agent loop writes their line (`SdkRequestTrace` in `src/observability/sdk_metrics.py`), with the short name
(`tool=search_docs`) and `source=agent client=agent`. `duration_ms` runs from the `ToolUseBlock` to the
`ToolResultBlock` with the same id, and `outcome` is `error` when that result has `is_error` (with a fixed `error`
text, never the result's) and otherwise `success`. A docs call with no result when the run ends is logged as `error`.
The `sre` tools are not logged by the loop, so no call writes two lines.

**Limit:** on the SDK path the `mcp` library behind `create_sdk_mcp_server` validates arguments against the tool's
`inputSchema` before the handler runs. A call with an out-of-range value, a wrong type or an unknown argument name is
refused there and writes no line. `/mcp` validates inside the tool, so its `invalid_args` calls are all logged.

Metric labels stay bounded: `tool_name` is `unknown` for an `unknown_tool` call (the name the client sent appears only
in the log line), and `client` holds only fixed values.

### SDK call and request lines

On the SDK path, `SdkRequestTrace` (`src/observability/sdk_metrics.py`) writes, on the `src.observability.sdk_metrics`
logger, one line per model API call and one per request, for `/ask`, `/ask/stream` and the CLI alike:

```
sdk_init tools=31 mcp_servers=sre:connected,docs:connected skills=0 plugins=2
sdk_call n=1 model=claude-opus-4-6 input=3 cache_read=12034 cache_creation=48211 output=212 elapsed_ms=8140
sdk_request calls=3 elapsed_ms=64210 first_message_ms=8102
```

- **`sdk_init`** comes from the CLI's init message, once per request: the number of tools the model sees, each MCP
  server with its status (spaces in a name become `_`), and the skill and plugin counts. It shows the CLI isolation
  holding (see "Agent CLI isolation" below): only `sre` and `docs`, no skills. The plugins counted are the CLI's own
  built-ins.
- **`sdk_call`** is one model API call, keyed on its message id. The CLI splits one API response into one
  `AssistantMessage` per content block, all with the same `message_id`. It runs a tool as soon as that tool's block is
  complete, so the tool's result (a `UserMessage`), a `RateLimitEvent` or a status `SystemMessage` can arrive between
  two blocks of one response. None of these closes a call: a call's line is written only when an `AssistantMessage`
  with another message id arrives, or when the request ends. A message with no `message_id` is a call of its own.
  - `input`, `cache_read` and `cache_creation` come from the blocks' `usage`.
  - `output` is the final count, from the call's `message_delta` stream event, whose `usage` is cumulative. The blocks
    carry only the start-of-message value (often 1 to 14 tokens). A stream cut off before `message_delta`, or a
    `message_delta` without usage, keeps the blocks' input counts and shows `output=-`: the blocks' output count is
    that placeholder, not a final count.
  - Without stream events no final count exists, so the line shows `output=-`. That is `invoke_sdk_agent()` (the
    `/ask` route and the CLI), which leaves `include_partial_messages` out, and the demo. The request's total output is
    still counted, from the `ResultMessage`, in `sre_assistant_llm_token_usage{type="completion"}`.
  - `elapsed_ms` is when the call's last block arrived, from the start of the request.
  - Messages from a subagent (`parent_tool_use_id` set) are not counted. The agent has no subagents: it has no
    built-in tools.
- **`sdk_request`** is written when the query loop ends, also when it raises: the number of calls, the request's
  elapsed time and the time to the first assistant message (`-` when none came).
- No message text is logged, only counts and times.

### Agent CLI isolation

The Agent SDK runs each request in a Claude Code CLI subprocess, and by default that CLI loads whatever Claude Code
setup the machine has: user and project settings, installed plugins with their skills and MCP servers, user MCP
servers, the signed-in account's claude.ai connectors, CLAUDE.md files and auto-memory. On a developer Mac that was
425 tools (33 MCP servers, 99 skills, 25 plugins), and the first API call of a question wrote 259,138 cache tokens.
The eval judge overflowed Haiku's 200k context the same way. It also put tools in reach that a read-only agent must
not have, such as the claude.ai Gmail and Slack connectors, and the agent ran with
`permission_mode="bypassPermissions"`, which approves any tool in the model's context: `allowed_tools` does not narrow
it (Agent SDK docs, "Configure permissions"). The agent now runs with `permission_mode="dontAsk"`, which denies every
tool not in `allowed_tools` (`mcp__sre__*`, plus `mcp__docs__*` when configured), as a second line behind the
isolation below.

So every `ClaudeAgentOptions` the app builds comes from `isolated_options` (`src/agent/sdk_isolation.py`):
`build_sdk_options`, the per-request rebuild in `stream_sdk_agent` and `invoke_sdk_agent`, the demo (through
`build_sdk_options`) and the eval judge. The isolation fields are not its parameters, so no caller can turn them off.

| Off | How |
| --- | --- |
| Filesystem settings, and the plugins and hooks they enable | `setting_sources=[]` (`None` loads every source) |
| MCP servers not passed in `mcp_servers` | `strict_mcp_config=True` |
| claude.ai connectors (also not fetched at startup) | `strict_mcp_config`, plus `ENABLE_CLAUDEAI_MCP_SERVERS=false` |
| Built-in tools (Bash, Read, Agent, …); MCP tools still load | `tools=[]` |
| Skills and slash commands | `skills=[]` and `--disable-slash-commands` |
| CLAUDE.md files | `CLAUDE_CODE_DISABLE_CLAUDE_MDS=1` (no option targets them) |
| Auto-memory | `settings={"autoMemoryEnabled": false}` |

The env vars are merged over the caller's env, which still blanks `ANTHROPIC_API_KEY` and the base URLs.
`_BLOCKED_BUILTINS` stays as a deny list behind `tools=[]`. The CLI's own built-in plugins (`cc-plugin-*@builtin`)
still load. After the change the same Mac's CLI listed 31 tools (`sre` only; `docs` too when configured), no skills
and no claude.ai servers, and the first call of the question "is the minecraft server happy and working?" wrote
10,920 cache tokens and read 12,401: 10.6 s for the whole answer.

### Metrics

| Metric                                     | Type      | Labels                                                 |
| ------------------------------------------ | --------- | ------------------------------------------------------ |
| `sre_assistant_request_duration_seconds`   | Histogram | `endpoint`                                             |
| `sre_assistant_requests_total`             | Counter   | `endpoint`, `status`                                   |
| `sre_assistant_requests_in_progress`       | Gauge     | `endpoint`                                             |
| `sre_assistant_tool_call_duration_seconds` | Histogram | `tool_name`, `source` (mcp/agent)                      |
| `sre_assistant_tool_calls_total`           | Counter   | `tool_name`, `status` (the call's outcome), `source`, `client` |
| `sre_assistant_tool_result_chars`          | Histogram | `tool_name`, `source` (successful calls only)          |
| `sre_assistant_mcp_http_requests_total`    | Counter   | `client`, `access` (verified/missing/invalid/unconfigured/off) |
| `sre_assistant_llm_calls_total`            | Counter   | `status`                                               |
| `sre_assistant_llm_token_usage`            | Counter   | `type` (prompt/completion)                             |
| `sre_assistant_llm_estimated_cost_dollars` | Counter   | —                                                      |
| `sre_assistant_component_healthy`          | Gauge     | `component`                                            |
| `sre_assistant_memory_store_enabled`       | Gauge     | — (1 = `MEMORY_DB_PATH` set and the database opened at startup; 0 = unset or failed to open) |
| `sre_assistant_info`                       | Info      | `version`, `model`                                     |
| `sre_assistant_reports_total`              | Counter   | `trigger` (scheduled/manual), `status` (success/error) |
| `sre_assistant_report_duration_seconds`    | Histogram | —                                                      |
| `sre_assistant_oauth_token_expiry_seconds` | Gauge     | —                                                      |
| `sre_assistant_oauth_token_remaining_seconds` | Gauge  | —                                                      |
| `sre_assistant_oauth_refresh_total`        | Counter   | `status` (success/error)                               |
| `sre_assistant_claude_credentials_healthy` | Gauge     | — (anthropic path only; 1 usable, 0 re-login needed)   |
| `sre_assistant_agent_errors_total`         | Counter   | `reason`                                               |
| `sre_assistant_upgrade_runs_total`         | Counter   | `status` (success/error)                               |
| `sre_assistant_upgrade_verdicts_total`     | Counter   | `verdict` (upgrade/hold/needs_you)                     |
| `sre_assistant_upgrade_last_success_timestamp` | Gauge | —                                                      |
| `sre_assistant_upgrade_deploys_total`      | Counter   | `outcome`                                              |
| `sre_assistant_incident_events_total`      | Counter   | `event`, `outcome`                                     |
| `sre_assistant_incident_explanations_total` | Counter  | `outcome`                                              |
| `sre_assistant_runbook_index_in_sync`      | Gauge     | — (1 = built from the runbooks present now and holds every chunk) |
| `sre_assistant_runbook_index_chunks`       | Gauge     | — (chunks in the live collection)                      |
| `sre_assistant_runbook_index_built_timestamp_seconds` | Gauge | — (0 = no manifest)                             |
| `sre_assistant_runbook_index_rebuilds_total` | Counter | `status` (success/error); rebuilds the check loop started |

### Architecture

Four layers:

1. **Metric definitions** (`src/observability/metrics.py`) — module-level `prometheus_client` singletons.
   Twenty-five metrics are created once at import time and shared across the process. The twenty-sixth,
   `sre_assistant_claude_credentials_healthy`, is registered by the lifespan only on the anthropic path, because an
   unlabelled gauge exports 0 from the moment it exists and would read as "login needs renewing" where no login is
   in use. Histogram buckets are tuned for expected latencies:
   request duration `[0.5s–300s]`, tool duration `[0.1s–15s]`, tool result size `[500–512k]` characters.

2. **LangChain callback handler** (`src/observability/callbacks.py`) — `MetricsCallbackHandler(BaseCallbackHandler)`
   transparently captures tool calls and LLM usage inside LangGraph's execution loop. A fresh instance is created per
   request (request-scoped `_start_times` dict) but writes to the shared module-level metric singletons. Each finished
   tool call goes through `observe_tool_call`, so the LangGraph path writes the same log line and metrics as the SDK
   tool server and `/mcp`. A tool with `handle_tool_error=True` turns its `ToolException` into a `ToolMessage` with
   `status="error"` and LangGraph reports it through `on_tool_end`, so the handler records that call as outcome
   `error`, `error_class=ToolException`, with the message text as `error`. On the SDK path,
   `src/observability/sdk_metrics.py` records LLM calls, tokens and cost, writes the `sdk_call` and `sdk_request`
   lines and observes the documentation MCP's tool calls; the SDK tool server's handler measures each `sre` tool call
   itself. Key design choices:
   - **No tool code changes** — the handler hooks into LangGraph's callback system, so every tool on the LangGraph
     path is instrumented, a new one included, without touching its code
   - **Works inside the agent loop** — LangGraph may call multiple tools in sequence before returning; the callback sees
     each individual call, unlike FastAPI middleware which only sees the outer request
   - **Error-resilient** — every callback method is wrapped in `try/except` so metrics never crash a request
   - **Cost estimation** — matches model name against a pricing table, falls back to conservative defaults for unknown
     models

3. **FastAPI instrumentation** (`src/api/main.py`) — request-level timing/counting on `/ask`, `/ask/stream`, and
   `/report` + `/metrics` endpoint + health gauge updates on `/health` + report metrics on `/report` + app info set at
   startup

4. **Tool call observers** — `observe_tool_call` (`src/observability/tool_calls.py`) is the only writer of the tool
   metrics and the `tool_call` line. `/mcp` calls it from `ToolCallObserver`, the SDK tool server from its handler, the
   SDK agent loop for documentation-MCP tools and the LangGraph path from the callback handler above. `McpAccessCheck` counts every HTTP request to `/mcp` in
   `sre_assistant_mcp_http_requests_total`. `/mcp` traffic has no request-level metric: its latency is the tool call
   duration.

### SLIs

Each SLI counts failures on every path, so each one can go red:

- **Tool call success rate (> 99%):** `sre_assistant_tool_calls_total{status="success"}` divided by the calls whose
  status is not `invalid_args` or `unknown_tool`, across both sources (`mcp` and `agent`). A client's bad arguments or
  made-up tool name is the client's mistake, so it counts against neither side of the ratio; `error`, `timeout` and
  `internal` count as failures. The dashboard, the weekly report and the memory store's baseline all use this
  definition.
- **LLM error rate (< 1%):** `sre_assistant_llm_calls_total{status="error"}` over all LLM calls. The LangGraph path
  counts each model call through `on_llm_end` / `on_llm_error`. The SDK path counts one call per request: `error` when
  the SDK returns no `ResultMessage`, returns one with `is_error`, raises, or is cancelled (the `/ask` timeout), and
  when the OAuth token check before the query raises or is cancelled. Each is counted once, around the token check
  and the query loop; otherwise `success`. A failure to record the SDK metrics
  logs a WARNING.
- **Availability (> 99.5%):** the average of `sre_assistant_component_healthy`, which `/health` sets for every
  component it checks, `mcp_server` included (see [MCP Server Endpoint](#mcp-server-endpoint)).
- **Latency p95:** recorded with no target. The request-duration buckets reach 300 s, since agent answers often take
  over a minute.

### Grafana Dashboard

`dashboards/sre-assistant-sli.json` provides a pre-built dashboard with:

- SLO overview stats (availability, tool success rate as defined above, LLM success rate)
- Request latency percentiles (p50/p90/p95/p99)
- Tool call rate by tool, service failures (`error`, `timeout`, `internal`) by tool and status, and call duration p95
  by tool and source
- Tool calls by `source` and by `client`
- `/mcp` HTTP requests by Access result (`sre_assistant_mcp_http_requests_total`), which counts every HTTP request to
  `/mcp` (initialize and tools/list too), not only tool calls
- LLM token usage and estimated cost
- Component health status

## Evaluation Framework

The eval framework tests the agent's end-to-end reasoning: does it pick the right tools, and does it produce good
answers? This is separate from unit/integration tests which mock the LLM entirely.

### How It Works

```
YAML eval case
  → loader.py parses into EvalCase model
  → runner.py patches settings (real OpenAI key + fake infra URLs)
  → runner.py sets up respx mocks from case definition
  → runner.py calls build_agent() + agent.ainvoke() directly
  → runner.py extracts tool calls from AIMessage.tool_calls
  → runner.py scores tool selection deterministically (must_call / must_not_call)
  → judge.py sends (question, answer, rubric) to the grading model
  → report.py prints per-case results + summary
```

### Two Scoring Dimensions

1. **Tool selection** (deterministic) — did the agent call the expected tools? Checks `must_call` (required tools) and
   `must_not_call` (forbidden tools). `may_call` tools are allowed but not required.
2. **Answer quality** (LLM-as-judge) — a grading model scores the answer against a human-written rubric and returns
   pass/fail with an explanation. On `openai` it is `gpt-4o-mini` at temperature 0 through `OPENAI_API_KEY`. On
   `anthropic` it is Claude Haiku 4.5 through the Agent SDK with no tools, signed in like the agent through the Claude
   Code login, never `ANTHROPIC_API_KEY` (#78). `make eval` checks the anthropic judge can sign in before the first
   case and exits 2 with how to sign in if it cannot.

### Design Choices

- **HTTP-level mocking** (respx) tests the full tool implementation — URL construction, headers, response parsing.
  Function-level mocking would only test tool selection.
- **Real LLM + mocked infrastructure** — the agent calls OpenAI for reasoning but all infrastructure APIs are mocked.
  This costs tokens but validates actual agent behavior.
- **`agent.ainvoke()` not `invoke_agent()`** — we need the full message list to extract `AIMessage.tool_calls`.
  `invoke_agent()` discards messages and returns only text.
- **Runbook search disabled** — the vector store requires on-disk data. Eval focuses on tool selection and answer
  quality; RAG retrieval is tested separately.

### Running

```bash
make eval                                          # Run all 33 cases (costs tokens)
make eval ARGS="--case alert-explain-high-cpu"     # Single case
uv run pytest tests/test_eval.py -v                # Unit tests (free)
uv run pytest tests/test_eval_integration.py -v    # Integration tests (free)
```

### Eval Cases

33 cases across 11 categories: alerts (4), Prometheus (14), Proxmox (2), PBS (1), TrueNAS (2), Loki (3), memory (3),
cross-tool (1), service location (1), diagnostic (1), elapsed time (1). Cases are YAML files in `src/eval/cases/`.

## Weekly Reliability Report

A weekly email to John, short enough to read on a phone: what needs him first, then log errors, backups, every app's
Claude cost and site traffic. Layout A of `docs/mockups/261208-weekly-email/`, chosen by John on
2026-12-08.

### Design: Direct Query + a Narrow LLM Call

The report module queries APIs **directly** (not through the LangChain agent) because:

- **Deterministic** — every section is always rendered (partial data on failure, never empty)
- **Cheaper** — one LLM call vs many agent tool calls
- **Faster and testable** — structured data collection, pure rendering

The LLM's only job is the "Needs you" list: at most three items, each a title (what is wrong) and an action (what
John should do), returned as a JSON array. It is told not to write counts, percentages, costs or dates. **Every number
in the email comes from the collected data.** When the call fails for good or the answer is not a usable array, fixed
rules write the list instead (stale backups, a datastore above 85%, firing alerts other than image updates, log-error
services still happening and red — see "Log errors: still happening or stopped?" below —, agent components below 99.5%
availability) and the email says so in one grey line. The LLM sees each rated service's status and is told to raise a
log-error service only when its status is red, never one that has stopped or is at its usual level.

### Data Flow

```
collect_report_data(lookback_days)
  |
  +-- _collect_alert_summary()      → Grafana API (rule count + firing alerts by name)
  +-- _collect_slo_status()         → Prometheus (p95, tool success, LLM errors, per-component availability)
  +-- _collect_claude_cost()        → Prometheus (llm_gateway_cost_usd_total by app + the agent's own counter)
  +-- _collect_loki_errors()        → Loki (errors by service + week-over-week delta, then together: error samples
  |                                   and one hourly range query, the timelines of the top 5 and new sources)
  +-- _collect_backup_health()      → PBS (datastore usage + backup freshness)
  +-- storage.collect_storage()     → TrueNAS pool.query (each pool's size and allocated) and Proxmox
  |                                   /nodes/{node}/storage (the local guest storage: zfspool, lvmthin, lvm), together
  +-- updates.collect_image_updates() → Prometheus (container_image_outdated, container_image_info) and the
  |                                   Upgrade Advisor's store (its latest verdict per container), read-only
  +-- _collect_site_traffic()       → together, then merged:
  |     traffic.collect_traffic()   → Loki (page loads in the Traefik log: visitors and pages per site, this week
  |                                   and last, referrer hosts, visitors per IP for the home split and the
  |                                   countries; seven instant queries, one at a time)
  |     cloudflare.collect_cloudflare() → Cloudflare GraphQL (visits and page loads per configured host; 14
  |                                   one-day queries, one at a time)
  |
  v
_load_previous_report()             → Memory store (last week's text, for the LLM's context)
  |
  v
_generate_needs_you(report_data)    → _generate_narrative(): one LLM call on _needs_you_input(), a compact slice
  |                                   (no image-update alerts, NaN removed); parse_needs_you() reads the JSON;
  |                                   rule_based_needs_you() when it fails. Exponential backoff on 429/5xx/network;
  |                                   scheduled: up to 6h retry budget, on-demand: no retry
  v
render.build_view(report_data)      → one ReportView (pure: no I/O, no settings)
render.render_text(view)            → plain text (multipart fallback, archive, make report)
render.render_html(view)            → HTML email, inline styles only
  |
  v
_archive_report(report_data, text)   → Memory store (plain text + data JSON, if configured)
_compute_post_report_baselines()     → Memory store (metric baselines, if configured)
```

All collectors run concurrently via `asyncio.gather()`, each wrapped in try/except. A collector failure produces `None`
for that section, which then reads "No data" — the report is always generated, even with partial data.

### Report Sections

1. **Title and meta line** — `3 things` (or `1 thing`, `Nothing needs you`), also the subject
   (`[SRE] Week 50: 3 things`; "need you" was cut on 2026-12-08); the report date and the period it covers in `USER_TIMEZONE`, e.g. "Tue 8 Dec · covers Tue 1 – Tue 8 Dec".
2. **Status board** — one row per section with a coloured dot: red = act on it, green = normal, grey = neutral or
   no data. Ordered green first, grey next, red last (John, 2026-12-08); within a colour, in section order. There is
   no "Needs you" row: the title already counts those items.
   - Image updates: grey "16 newer images · 12 to upgrade by hand"; red when the advisor waits for John's approval on
     an outdated container ("1 waiting for your approval"); green when every image is up to date.
   - Log errors: red when any rated service is red, with the number that are unresolved ("17,653 · 5 unresolved");
     grey "… · 1 unresolved, at its usual level" when none is red; green "… · all resolved". Without timelines (the range query failed) it falls back to the week-on-week row:
     red when a new source appeared (no errors last week, at least 10 this week) or the total rose more than 25% on
     last week; green otherwise.
   - Data storage: "18 of 18 backups fresh · fullest: local-zfs (Proxmox) 74%". Red when a backup group is stale
     (older than 24 h), or a NAS pool, the Proxmox guest storage or a PBS datastore is above 85% full
     (`render.DISK_FULL_PERCENT`); green otherwise.
   - Claude cost: red when the week's total across all apps is above `REPORT_COST_WARN_USD` (default $50).
   - Site traffic: always grey (fewer visitors is nothing to fix): "214 visitors · busiest: journal". Traefik's
     numbers only (Cloudflare counts visits, another unit); "no data" when Loki did not answer.
3. **Needs you** — the numbered list (LLM or rules).
4. **Image updates** — "16 containers have a newer image" on its own emphasised line, from the container-status
   exporter. Then the ones to upgrade by hand in groups, one per host and command: the host as a dark subheading with
   its command on the same line ("media vm `make media-stack-upgrade`", or "no make target"; a host's groups without
   a command last), then its containers as pills. A pill's colour is the update's size (`render.update_kind`): green
   a minor update (same major version, or the same tag rebuilt, `latest`, `24.04`), orange a major version (its
   versions inside: "prowlarr · 2.6 → 3.1"), white when a version is missing or not a number. No colour key: John
   had one removed on 2026-12-09. `REPORT_UPGRADE_COMMANDS` holds
   the commands: `command=container container;command=container`, checked at startup; home-server sets it from
   `infra_vm_sre_report_upgrade_commands`. Then the ones the Upgrade Advisor deploys itself, as pills with its verdict
   ("dozzle · held: too new", "loki · upgrade approved", "navidrome · waiting for you" in red), coloured the same way.
   Pills since 2026-12-08: a comma list ran into one block, and grey pills had too little contrast. The advisor's containers are those it has a
   verdict for. It replaced the footer line "N image updates pending, in Monday's advisor digest.", which John found
   hidden (2026-12-08) and which counted Grafana's image alerts: they covered 12 containers when the exporter had 16,
   and the advisor deploys only 4 of them. Those Grafana alerts (`render.IMAGE_UPDATE_RULES`) are still never listed
   as faults or given to the LLM.
5. **Log errors** — the top 5 services by count, each with a strip of its week, the count and its status:
   "Unresolved" (red when new, rising or constant, grey otherwise) or "Resolved" (green), beside the service's name; the
   count follows the strip directly (no right-aligned column).
   The reason (new, up 214%, usual level), the strip key and the line for the other services were cut on 2026-12-08:
   they did not change what John does. Without timelines the rows show W2's grey bars and the status "—". The plain
   text has the same rows without the strip: `- mikrotik_exporter (unresolved): 7,469`,
   `- journal-server (resolved): 139`.
6. **Data storage** — all backups fresh (by type) or the stale groups in red, then one row per disk with how full it
   is (a bar on a light track, the percent, used of total), fullest first: the NAS pools, the Proxmox guest storage,
   the PBS datastores. Percentages are the ones each product's UI shows: TrueNAS's pool allocated over size, Proxmox's
   storage used over total. A source that did not answer is named in a muted line.
7. **Disk spindowns** — per NAS hard disk, named by its pool, spindowns a day on average over the period, in a cell
   coloured as Grafana's Home Server "Total Spindowns" table colours them (continuous green-yellow-red, 0 to 20 a day:
   `render.SPINDOWN_SCALE_PER_DAY`). Nothing else: the weekly total and the serials were cut on 2026-12-08. The count is that panel's query (minutes in which
   `disk_power_state{type="hdd"}` went from spinning to standby) over the period. The exporter labels every disk
   `pool="none"`, so TrueNAS `disk.query` names it by its WWN (`lunid`); without TrueNAS the row reads the WWN. `src/report/hardware.py`.
8. **Power** — the average of the Home Assistant power sensor `REPORT_POWER_ENTITY` (default
   `sensor.tech_shelf_power`) over the period, the figure alone (the kWh is archived, not shown). The figure is coloured by the
   "Tech Shelf Power" panel's thresholds (`render.POWER_STEPS`): dark green below 73 W, light green to 76 W, yellow to
   80 W, and no colour from 80 W, as Grafana's "transparent". Empty `REPORT_POWER_ENTITY` leaves it "no data".
9. **Claude cost** — per app, largest first, grey bars, the total in the heading. The LLM gateway's
   `sum by (app) (increase(llm_gateway_cost_usd_total[7d]))` plus the agent's own
   `sre_assistant_llm_estimated_cost_dollars_total` as `sre-agent` (the agent does not call through the gateway). Apps
   under half a cent are left out; token counts are not shown. If one of the two queries fails, the other is kept and
   the missing source is named.
10. **Site traffic** — per site, most visitors first: grey bars, visitors and page loads; the heading has the total
   and last week's. Then the Cloudflare rows, marked `CF`, in `REPORT_CLOUDFLARE_HOSTS` order: visits instead of
   visitors. A grey note says where the counts come from; one muted line more when Cloudflare is not configured or
   could not be read. The change column, the home count, the outside visitors by country and "Came from" were cut on
   2026-12-08 (they did not lead to a decision); the collectors still read them and the archive keeps them.
   See "Site traffic" and "Cloudflare Web Analytics" below. `render.TrafficData` is the contract between the
   collectors and the renderer (module docstring of `src/report/render.py`).
11. **Footer** — the sent-by line.

The SLO and tool-usage tables are no longer in the email: the agent's SLIs feed the "Needs you" input instead, where a
component counts as degraded below 99.95% (`render.DEGRADED_AVAILABILITY`). NaN and infinite values from Prometheus
(for example a p95 over a week with no `/ask` requests) are read as missing.

### Log errors: resolved or unresolved?

John (2026-12-08): "the most important thing for me to know is if an issue is ongoing or if its resolved". Option C of
mockup question 2 (`docs/mockups/261208-weekly-email/`): the top 5 table stays, with a strip and a status column in
place of the change on last week.

- **The query:** after the instant counts, one range query (`/loki/api/v1/query_range`, 30 s timeout) for the top 5
  services plus up to 5 new sources outside them, so a new source that has already stopped is not raised:
  `sum by (service_name) (count_over_time({detected_level=~"error|critical", service_name=~"<names>"}[1h]))`, `step=1h`,
  `end` = the report's end rounded up to the hour, `start` = that minus `REPORT_LOOKBACK_DAYS`. In the regex `-` and `_` match either (the counts
  merge such names); everything else is escaped. It runs alongside the error-sample queries.
- **The hours:** Loki stamps each point at the **end** of its hour. Because the query is asked on whole hours, every
  stamp is a clock hour whether or not Loki aligns its steps, and the last point covers the hour the report runs in.
  The timeline is the 168 clock hours (7 days) ending at `end` rounded up to the hour (`render.timeline_hour_end`);
  `render.timeline_index` puts each point in the hour that ends at its stamp.
  `report_data["loki_errors"]` keeps the timelines and `timeline_end`, so the archive holds them.
- **The status rules** (John: "As proposed"; constants in `src/report/render.py`):
  - **Resolved** (green) — no error in any hour that overlaps the last 24 h (`STOPPED_AFTER_HOURS`). It means the
    errors stopped, not that anyone fixed them.
  - **Unresolved, red** — an error in the last 24 h, and new (no errors last week, at least 10 this week), up more
    than 50% on last week (`RISING_SHARE`), or constant: errors in at least 75% of the hours since first seen
    (`CONSTANT_SHARE`), first seen at least 6 h before the end (`CONSTANT_MIN_HOURS`).
  - **Unresolved, grey** — an error in the last 24 h, at its usual level.
  - The cell says only "Resolved" or "Unresolved" (John, 2026-12-08: whether to look into it is the one decision the
    section leads to). It said "Still happening" or "Stopped · last seen Thu 07:00" until then, and the reason
    ("new", "up 131%", "constant", "usual level") before that; the LLM's input still carries the reason.
  - Only red services can become "needs you" items, by the rules or by the LLM.
- **The strip:** a nested table of 28 cells, 7 × 14 px, one per 6 hours counted back from the end; a grey ramp
  (`render.STRIP_GREYS`, white = none) scaled to the service's own busiest block, a darker 1 px divider before the
  last 4 cells (the last 24 h) and a faint line between days. Five strips add about 11 KB (the 2026-12-08 preview
  was 21 KB in all); a test keeps the whole email under 60 KB, well below Gmail's 102 KB clipping limit.
- **Failure:** a failed or slow range query is logged and leaves the timelines out: the table shows counts, W2's bars
  and status "—", the board row and the rules fall back to new sources, and nothing else changes.

### Site traffic

`src/report/traffic.py` counts the sites behind Traefik (the apps page and the apps it shows: apps, finances, journal,
tracker, timer, sre, library) from Traefik's access log in Loki, with the Site visitors dashboard's own expressions,
so the email's numbers equal that dashboard's over the same seven days with its "Leave out IPs" box cleared. The
counting itself is home-server's (`documentation/site-analytics.md`): Alloy labels each page load in the access log
`analytics="page"`.

- **What a visitor is:** a distinct IP address. A phone on mobile data, or a laptop with IPv6 privacy addresses, can
  count more than once; one IP on two sites counts once in the total and once per site.
- **The queries:** instant queries (`/loki/api/v1/query`, `time` = the report's end), each over `[7d]`
  (`REPORT_LOOKBACK_DAYS`), and the same with `offset 7d` for last week. All read only the stream
  `{service_name="traefik", analytics="page"}`, then `traffic.PAGE_LOAD_PIPELINE`: the dashboard's `regexp` line
  parse and its user-agent filter (bots, monitors, link previews, AI fetchers), copied verbatim. No IP is left out.
  A test pins the first three queries below against the dashboard's expressions with an empty "Leave out IPs" box,
  copied into the test (the home-server repo is not in CI).
  - visitors per site: `count by (site) (sum by (site, ip) (count_over_time(<page loads> [7d])))`
  - page loads per site: `sum by (site) (count_over_time(<page loads> [7d]))`
  - total visitors: `count(sum by (ip) (count_over_time(<page loads> [7d])))`
  - referrer hosts: `count by (ref_host) (sum by (ref_host, ip) (count_over_time(<page loads> | ref_host!="" [7d])))`
  - visitors per IP: `sum by (site, ip) (count_over_time(<page loads> [7d]))`, the visitors query's inner sum, so Loki
    reads the same lines and holds the same series; this week only
  - last week: visitors per site and the total, with `[7d] offset 7d`
- **Loki's memory:** a 30-day scan of every Traefik line OOM-killed Loki on 2026-12-07, so the email never reads a
  broader stream, and its seven queries run one after another (30 s timeout each), never together.
- **Home and outside (`REPORT_TRAFFIC_HOME_IPS`):** the home connection's IPs, a Python regex matched against the whole
  address; alternatives for several (`203\.0\.113\.7|2001:db8:feed:.*`). List the IPv6 prefix too when the home
  connection has one: a phone on IPv6 otherwise counts as an outside visitor. Home visitors are counted like everyone
  (the rows and the totals include them) and split out from the per-IP answer into each site's `home_visitors` and
  the total. Since 2026-12-08 the email no longer shows the split (John: it did not lead to a decision); the archive
  keeps it. The public IP is not written in this public repo; production sets it in home-server's `.env` template.
  An invalid regex is refused at startup.
- **Countries** (archived, not shown since 2026-12-08): "Netherlands 3, Germany 1, United States 1": the distinct
  outside IPs (one IP on two sites counts once) by country, the top 5 by visitors then by name, the rest as "N
  other", then "unknown N" for addresses with no registry country (private, reserved, or the tunnel's own LAN
  address when a request reaches Traefik without the client's). `src/report/countries.py` looks each address up
  offline with `iptocc`: the country a Regional Internet Registry assigned the block to, from the registries' public
  delegation files embedded in its wheel (MIT OR Apache-2.0, 0.6 MB, a release a night). The name comes from
  `tzdata`'s `iso3166.tab` (public domain), so "Britain (UK)" reads as the tz database writes it. No account, key,
  download or network call: `uv sync --frozen` installs both wheels into the image like any dependency, and
  Dependabot's weekly lockfile update refreshes the registry data. A registry's country is where the block is
  registered, not where the device is (about 95% agreement with commercial geolocation for IPv4); good enough to tell
  the Netherlands from elsewhere. The archive keeps every country (`report_data["traffic"]["countries"]`), the email
  the top 5.
- **Not counted as assistants:** Anthropic's MCP and connector traffic (`160.79.106.0/24`, user agent `Claude-User`)
  never reaches these counts. On 2026-12-08 the Traefik log held 7,525 lines from that range over 7 days, none
  labelled `analytics="page"` (they are API calls, not page loads), and the pipeline's user-agent filter drops
  `claude` anyway. So the email has no "claude.ai" bucket.
- **`REPORT_TRAFFIC_APPS_PAGE_HOST`:** the apps page's host. Its referrals read "apps page", and the other hosts of
  its domain (a site referring to itself or to another of John's sites) are left out of the archived referrers, as
  the dashboard leaves them out. Empty keeps every referrer host as it is.
- **Failure:** Loki not configured, or any of this week's counting queries failing (an HTTP error, a timeout, a
  non-vector or non-finite answer), leaves the section at "No data: Loki did not answer or is not configured." with a
  grey board dot. When only last week's queries fail, this week is shown without changes. When only the per-IP query
  fails, or answers more than 500 (site, IP) series (`traffic.MAX_IP_SERIES`, Loki's own `max_query_series`), the
  rows and totals stay and the archive has no home split or countries.
- **History:** counting began on 2026-12-07 (the access log had no user agent before), so the first report's last
  week is empty and every site shows "new". Loki keeps 31 days.
- **Archive:** the data JSON saved with each report holds the traffic too (`report_data["traffic"]`).

The blog and Parkahead are not behind Traefik, so they are not in these counts: they come from Cloudflare (below).

### Cloudflare Web Analytics

`src/report/cloudflare.py` adds one row per host in `REPORT_CLOUDFLARE_HOSTS` (production:
`blog=johnmathews.is,parkahead.eu`), read from Cloudflare Web Analytics, the beacon on those sites
(home-server `documentation/site-analytics.md`). A row is named by its `name=` (`blog`), else by the host's first
label (`parkahead`). Until 2026-12-08 the blog row counted `python-blog.johnmathews.is`, the 2022 blog John keeps as a
time capsule, not the live one.

- **What it counts:** page loads (`count`) and visits (`sum.visits`). Cloudflare has no unique-visitor count, so the
  rows say visits, never visitors, and their numbers are never added to the board's visitor total. The beacon never
  reaches the household (AdGuard blocks it) nor anyone with an ad blocker; the note under the table says so. So its
  rows are outside visits only and carry no "home" count, and they are not in the archived countries (Cloudflare's
  GraphQL has a country dimension, but the countries are Traefik's distinct IPs).
- **The query:** `POST https://api.cloudflare.com/client/v4/graphql` with `Authorization: Bearer
  <CLOUDFLARE_ANALYTICS_TOKEN>` (Account Analytics Read only):
  `viewer { accounts(filter: {accountTag: $a}) { rumPageloadEventsAdaptiveGroups(limit: 50, filter:
  {datetime_geq: $s, datetime_lt: $e}) { count sum { visits } avg { sampleInterval } dimensions { requestHost } } } }`.
  `site_info/list` is not used (this token may not read it).
- **One query per day:** a query over a whole week is sampled and unstable (on 2026-12-08 the same blog week came
  back 60, 77 or 100 depending on the query's shape, all multiples of 10). One query per 24-hour slice gave the same
  numbers on every run. So the collector sends 14 queries (`2 × REPORT_LOOKBACK_DAYS`), one after another, 15 s
  timeout each: contiguous 24-hour slices ending at the report's end (cut to the minute), the same window as the
  Traefik rows, and sums them per host and week. Even then an older day can come back sampled
  (`avg.sampleInterval` 10, on 2026-11-25): a week with a sampled day reads "about" (its visits and pages for this
  week, its change for last week).
- **Hosts:** only the listed hosts, matched case-insensitively against `requestHost`, so `localhost` (Parkahead's
  tests) and the hosts the Traefik rows already count (the apps page's domain) are left out. A listed host with no page loads is
  a row of zeros, never hidden: a configured site that counts nothing points at a beacon problem. Each row is named by
  the host's first label (`python-blog`, `parkahead`; `www.` skipped), or the whole host when two would share it.
- **Not configured:** any of `CLOUDFLARE_ANALYTICS_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`, `REPORT_CLOUDFLARE_HOSTS` empty
  sends nothing; the Traefik rows render as before plus "Cloudflare Web Analytics not configured."
- **Failure:** an HTTP error, a timeout, a GraphQL `errors` array (even with HTTP 200), no account or an answer of
  another shape fails the whole collection at that day (a partial week would be a wrong sum) and stops the rest. The
  Traefik rows stay, plus "Cloudflare Web Analytics could not be read; its sites are left out this week." Logs give
  the status code or the exception class, never the request (its headers hold the token). When Loki fails but
  Cloudflare answers, the section shows the Cloudflare rows alone, the board reads "no data".
- **Archive:** each Cloudflare row is in `report_data["traffic"]["sites"]` with `source: "cloudflare"`, and
  `report_data["traffic"]["cloudflare"]` holds the state (`ok`, `not_configured`, `failed`).

### Cloudflare counts in Loki, every 3 hours

The blog and Parkahead are not served through Traefik, so home-server's Site visitors dashboard cannot count them
from the access log. `src/report/cloudflare_export.py` writes their Cloudflare counts into Loki, where that dashboard
reads them over its own time range (John, 2026-12-08: "bring cloudflares numbers into grafana ... every 3 hours").

- **What it writes:** one line per `REPORT_CLOUDFLARE_HOSTS` site per finished 3-hour UTC window (00, 03, ... 21 h),
  stamped at the window's start, in `{service_name="cloudflare-analytics", site="<row name>"}` (the email's row
  names: `blog`, `parkahead`), as logfmt: `page_loads=4 visits=3 sampled=false host=johnmathews.is`. A quiet window is
  a line of zeros. `sampled=true` when Cloudflare sampled an hour of it.
- **When:** `CLOUDFLARE_EXPORT_CRON`, in UTC whatever `USER_TIMEZONE` says (default `20 */3 * * *`: 20 minutes after
  each window ends; a window counts once it is 15 minutes old). It runs only when the token, account, hosts and
  `LOKI_URL` are all set; an empty cron turns it off. One manual run: `python -m src.report.cloudflare_export`.
- **No double counts:** the stream's newest line is the watermark; each run exports only the windows after it. If
  Loki cannot say, nothing is pushed. Every Cloudflare query (one per UTC day, grouped by host and hour) runs before
  the one push, and any failure pushes nothing, so no gap is left behind the watermark.
- **Backfill:** an empty stream starts 6 days back, because Loki refuses lines older than a week.
- **Metrics:** `sre_assistant_cloudflare_export_runs_total{status}` (`ok`, `failed`, `error` for an exception) and
  `sre_assistant_cloudflare_export_last_success_timestamp`.

### Delivery

- **Subject** — `Week <ISO week>: N things need you` or `Week <n>: nothing needs you`, from `GeneratedReport.subject`;
  `send_report_email` adds the `[SRE]` prefix once.
- **On-demand** — `POST /report` returns the plain text and, when SMTP is set, emails the report with the same
  subject as the scheduled one
- **Scheduled** — APScheduler `AsyncIOScheduler` with a cron expression (`REPORT_SCHEDULE_CRON`, evaluated in
  `USER_TIMEZONE`). Production's `0 20 * * 1` fires on **Tuesday** 20:00: APScheduler 3's `from_crontab` numbers
  weekdays from Monday = 0, unlike cron. A day name (`0 20 * * tue`) means the same in both and avoids the ambiguity.
  John keeps the Tuesday send (2026-12-08).
- **CLI** — `make report` prints the plain text to stdout; `make report-preview` writes `report-preview.html` and
  `report-preview.txt` into the checkout from live data (needs `.env`) and prints the subject. Neither sends email.
- **Email** — multipart/alternative (HTML + plain-text fallback) via Gmail SMTP with STARTTLS (if `SMTP_*`
  configured). The HTML uses inline styles only: Gmail drops `<style>` blocks and CSS variables, and a test checks
  that neither appears.

### Metrics

| Metric                                  | Type      | Labels                                                 |
| --------------------------------------- | --------- | ------------------------------------------------------ |
| `sre_assistant_reports_total`           | Counter   | `trigger` (scheduled/manual), `status` (success/error) |
| `sre_assistant_report_duration_seconds` | Histogram | —                                                      |

## Agent Memory Store

Phase 7 adds persistent memory via SQLite, enabling the agent to accumulate knowledge across sessions. It is on in
production since 2026-12-05 ([ADR-0010](adr/0010-the-memory-store-is-on.md)): the infra VM sets
`MEMORY_DB_PATH=/app/memory/memory.db` on a directory owned by uid 1001. Where `MEMORY_DB_PATH` is unset, startup logs a
WARNING, `sre_assistant_memory_store_enabled` reads 0, and the memory tools, baselines, report archive and query
patterns below do nothing.

### Storage

SQLite database at the path configured by `MEMORY_DB_PATH` (empty = disabled). Mount its parent as a writable
directory, not the file alone: WAL mode writes `-wal` and `-shm` files next to the database. Uses WAL mode for concurrent reads,
`CREATE TABLE IF NOT EXISTS` for idempotent schema initialization, and parameterized queries to prevent SQL injection.

### Startup status

`log_memory_status()` (`src/memory/store.py`) runs once in the app lifespan, beside the incident explainer status, and
sets the `sre_assistant_memory_store_enabled` gauge:

- `MEMORY_DB_PATH` empty: one WARNING naming `MEMORY_DB_PATH`, gauge 0. The store is off by choice, so request paths
  return early and log nothing per request.
- Path set and the database opens (a missing file is created, as on first use): INFO, gauge 1.
- Path set but a directory, or any other open failure: ERROR (with the exception class), gauge 0.

Once the store is configured, a failed read or write in the context helpers, the agent prompt builders or the report
generator logs a WARNING with the traceback. `/health` does not report the memory store.

### Schema (4 tables)

- **`reports`** — archived weekly reports with full markdown, JSON data, and summary metrics (active alerts, SLO
  failures, log errors, cost). Indexed by `generated_at`.
- **`incidents`** — incident journal with title, description, root cause, resolution, severity, services, and session
  linkage. Indexed by `alert_name` and `created_at`.
- **`metric_baselines`** — computed avg/p95/min/max per metric over a lookback window. Indexed by
  `(metric_name, computed_at)`.
- **`query_patterns`** — recent user questions and tools used, enabling the agent to see common query topics. Indexed by
  `created_at`. Auto-cleaned to keep the most recent 100 entries.

### Agent Tools (4, conditional on `MEMORY_DB_PATH`)

- `memory_search_incidents` — search past incidents by keyword, alert name, or service
- `memory_record_incident` — record a new incident during investigation
- `memory_get_previous_report` — retrieve archived weekly report(s)
- `memory_check_baseline` — check if a metric value is within the normal range

### Integration Points

- **Report generator** — after generation, auto-archives the report to the memory store and computes metric baselines
  from Prometheus. Loads the previous report as context for the LLM narrative.
- **Agent build-time** — `_get_memory_context()` loads open incidents and recent query patterns into the system prompt so
  the agent starts each session aware of ongoing issues and common user topics.
- **Agent post-response** — `_post_response_actions()` saves query patterns (question + tools used) and detects
  investigation conversations that warrant recording as incidents (suggests `memory_record_incident`).
- **Prometheus tool** — `prometheus_instant_query` enriches results with baseline context (avg/p95/min/max) when
  baselines exist for the queried metric.
- **Grafana alerts tool** — `grafana_get_alerts` appends past incident history for any active alert names found in the
  memory store, giving the agent immediate context about recurring issues.
- **System prompt** — guidance for when to use memory tools (search incidents before investigating, record root causes,
  check baselines for anomaly detection).

### Source Layout

```
src/memory/
├── __init__.py
├── store.py        # Connection management, schema init, typed CRUD (4 tables)
├── models.py       # TypedDicts: ReportRecord, IncidentRecord, BaselineRecord, QueryPatternRecord
├── tools.py        # 4 LangChain tools, registered through TOOL_SPECS
├── context.py      # Build-time & per-request context: enrichment, incident suggestion
└── baselines.py    # Metric baseline computation from Prometheus
```

## Upgrade Advisor

A daily job inside `sre-agent` that reviews pending third-party image updates, emails a weekly digest (and an urgent
email for a new security fix) and, on
approval, deploys and verifies them. Optional: it runs only when the config path, DB path, WUD credentials and public
base URL are set (and `UPGRADE_ADVISOR_CRON` for the schedule). Approvals additionally need `CF_ACCESS_TEAM_DOMAIN`,
`CF_ACCESS_AUD` and `UPGRADE_ADVISOR_APPROVER_EMAILS`; without them every approval is refused, and startup logs one
warning naming the missing settings. Code: `src/upgrades/`, approval endpoint `src/api/upgrades.py`, schedule in
`src/report/scheduler.py`.

### What runs when

- **Daily (cron, user timezone):** verify pending deploys, read What's Up Docker (WUD) for each allowlisted
  container, gate and review each pending update (reusing a recent review), save verdicts, then decide the email
  (below): a weekly digest, an urgent email or none. Only what the email carries is batched.
- **On approval (POST):** background, sequential deploys through WUD's API; each is verified
  `UPGRADE_ADVISOR_VERIFY_DELAY_SECONDS` (default 300) after its WUD trigger returned (the row's `settled_at`; a
  trigger can take up to 600 s), and by the next daily run if the process restarted.
- **On startup** (advisor configured): `verify_pending()` once in the background, and the last-success gauge is
  seeded from the store (`advisor_state`), so a restart neither forgets pending deploys nor resets the gauge.
- **Dry run:** `make advisor` / `python -m src.upgrades --dry-run`. Prints which email a real run would send and
  its content; sends no email, creates no batch or verdict rows, marks nothing as emailed, skips verification. It does record first-seen times, which start the minimum-age clock.

### Verdict rules (code decides, the model only advises)

- Digest-only: a WUD tag change is a `hold`. A candidate with no matching GitHub release is a `hold` ("unreleased
  build"). `min_age` (default 72 h) counts from the advisor's own first sighting of the candidate digest, with 1 h
  of slack (eligible at `first_seen + min_age - 1 h`): the daily runs start seconds apart, and without it the run
  three days later could land just short of 72 h and hold the candidate another whole day. If no release matched
  and any registry tag lookup failed, the item is an error, not an "unreleased build". A tag the registry does not
  have (404, e.g. CI still building, or a tag format the project never publishes) is an answer, not a failure: it
  matches nothing. A 404 for an unknown repository (`NAME_UNKNOWN`) is still a failure, so a misconfigured entry
  errors instead of holding every candidate as unreleased. When the watched tag is major-only (`1`, `v3`), only releases of that major are considered, before the
  10-lookup cap, so a maintained back-branch is not crowded out by newer majors (leading zeros do not count as a major tag). If that major has no release, a warning is logged and all releases are used. `list_releases` fetches up to four pages of 30 (stopping on a short page or at 120), each its own size-capped request; a later-page failure keeps the earlier pages.
- Forced `needs_you`: a major version (or a `0.x` minor) change, a candidate not newer than the running version, an
  unknown running version, a failed review, and an ambiguous or unparseable model answer (anything but exactly one
  JSON object).
- Otherwise the model (no tools) returns `upgrade`, `hold` or `needs_you` with relevant changes, risks, https
  links and a `security` flag (true only for a fix of a published CVE or GHSA vulnerability). `is_security` also
  counts a review as a security fix when a link or relevant change names a `CVE-YYYY-N` or `GHSA-` id; reviews
  stored before the flag existed read as `false`. Release notes, issues and operator context files are fenced as untrusted data with a per-prompt nonce.
- A stored review is reused, without a model call or a new row, while the same (container, running digest,
  candidate digest) is pending, the review is under 7 days old, it is a model review (not a gate hold or a failed
  review) and no other verdict of the container is newer. At 7 days the model is asked again: the same verdict
  refreshes the row in place (its emailed link stays valid), a different one is a new row and supersedes it.
- One batch per run holds the `upgrade` and `needs_you` verdicts not already in a batch; its single-use link lives
  `UPGRADE_ADVISOR_BATCH_TTL_HOURS` (default 192 h, 8 days).

### Approval and deploy

The email link is `{UPGRADE_ADVISOR_PUBLIC_BASE_URL}/upgrades/batches/{id}#token=...`, behind Cloudflare Access.
Three routes, each first checking (in this order) that the advisor is configured (else 404), the Access JWT (else the
generic denied page, so unauthenticated callers never learn the config state), that an approver is listed (else
"Approval is not configured on this server") and that the JWT email is one of them:

1. `GET /upgrades/batches/{id}` serves a launcher: one inline script, pinned by hash in the CSP, copies the token from
   the fragment into a form, clears the fragment with `history.replaceState` and POSTs it. It reads no token and
   touches no state; without JavaScript a `<noscript>` note explains. Browsers keep a fragment across plain redirects
   but not necessarily across an interactive Access sign-in, so the first click after the Access session expired can
   arrive without the token. The page then says "This link has no approval token. If you just signed in, open the
   link from the email again (nothing has been used up)": the second click, now signed in, carries it.
2. `POST /upgrades/batches/{id}/view` (form: token) runs `check_batch` (no write; 403 invalid, 410 used/expired) and
   renders the review page. Superseded items are unticked and labelled.
3. `POST /upgrades/batches/{id}` (the review page's Approve form, action `../{id}`) deploys. Order: bounded form,
   `check_batch`, ids, `validate_selection`, `consume_batch`, record decisions, start the background deploys, answer
   at once ("approved by X; deploying N") with the same what-happens-next note as the advisor email (`AFTER_APPROVAL`).

Per ticked item a deploy happens only if it is still the newest verdict of its container (any newer verdict,
including a hold, supersedes it), WUD still offers exactly the reviewed digest, and that digest is not already
running; otherwise it is recorded `skipped`. A deploy row is written *before* WUD is asked (`outcome=triggering`,
with the pre-deploy digest); if that write fails nothing is triggered. The row's `trigger_state` then records how the
trigger ended: `triggered`, `trigger_error` (WUD error, our 600 s timeout, or a bug) or `interrupted` (shutdown),
and `settled_at` when. The 600 s is a hard total deadline (`asyncio.timeout` around the request; httpx's own timeout
is per operation and alone could be outlived by a slowly trickled answer).
Every settled row becomes `pending_verify`; `triggered` and `trigger_error` are verified after the usual delay. If
the settle write failed, the row stays `triggering`: the scheduled verification skips it (with a warning), and a later
`verify_pending` reaps it as `interrupted` (below) and verifies it then. Shutdown waits 5 s for in-flight deploys (inside Docker's 10 s stop timeout); a
`triggering` row older than the trigger deadline plus 60 s of grace (a hard kill) is settled as `interrupted` by
`verify_pending`, with `settled_at` = `started_at` + 600 s, the latest moment the trigger could have been running.

### Verification and email

`verify_deploy` checks: WUD's running digest equals the approved one, the readiness URL answers 2xx, and Loki shows no
error burst (more than `max(10, 3 x baseline from an hour earlier)` error-like lines in 5 minutes). Loki being
unavailable is a warning, not a failure ("verified with warnings"). A compare-and-set on the pending row makes the
outcome, email and metric happen once. When the trigger was not confirmed (`trigger_state` `interrupted` or
`trigger_error`) and WUD still runs the recorded pre-deploy digest, the outcome is `failed` "not deployed (...)"
and the email says to approve again, without restore advice. A failure or digest mismatch emails at once with the
latest PBS backup time (`pbs_latest_backup_time`) as the recovery step.

The advisor runs daily but emails only when `plan_email` (`src/upgrades/job.py`) says so:

- **Weekly digest** on `UPGRADE_ADVISOR_DIGEST_WEEKDAY` (default `mon`, in `USER_TIMEZONE`), only when there is
  something to do: an item to approve or decide, or a container that could not be reviewed. Held items and deploy
  results go in a digest but never cause one. It batches every undecided item; one already in a batch (an urgent
  email's, or a send that failed) is cloned into a new row, so the digest's link carries it and the older link is
  superseded.
- **Urgent email** at once for an item to approve or decide that `is_security` marks and whose candidate has not
  been emailed yet. It shows and batches only those items. A digest day that is also urgent sends one digest.
- **Nothing** otherwise. A candidate the approver left unticked (a `decisions` row with `approved = 0`) is never
  emailed again; a new candidate digest starts afresh.
- After a successful send the carried verdicts get `notified_at` and `email_state.last_sent_at` is set. (When the
  column was added, verdicts already in a batch got their batch's time: the old daily email carried every batch.) A digest
  that fails to send is owed (`email_state.digest_overdue_since`) and goes out on the next run with something to
  do; an urgent one is simply retried, as its verdicts were never marked.
- Deploy results cover the time since the last sent email (the last 7 days before the first one).
- Failed or mismatched deploys and a run that cannot start still email at once (`verify.py`, `render_abort`).
- Subjects: "Upgrades this week: 1 to approve, 1 to decide" (zero parts left out; "1 couldn't be reviewed" counts
  errors), or for an urgent email "Security fix: traefik v3.8.0 needs your decision" / "... is ready to approve"
  ("Security fixes: 2 upgrades need you" for several). `send_report_email` puts `[SRE]` in front of every SRE
  agent email's subject (advisor, failed deploy, weekly report), and the From name is "SRE agent".
- Risks and relevant changes are asked of the model as short phrases (at most 12 words), and the summary as one
  sentence, so the card stays short; the renderer still cuts each risk at 160 characters.
- Layout (`src/upgrades/email.py`): one "Review and approve" button, then the three `AFTER_APPROVAL` lines as small
  text (deploy, check a few minutes later, email immediately on failure, results in the next email). Then the
  sections "To approve", "To decide", "Couldn't review", "Deployed since the last email" and "Waiting", each left
  out when empty.
- Each actionable item is one short card: the container, `running → candidate` (from the verdict, "unknown" when
  missing), a "Security fix" tag when `is_security` marks it, the model's summary cut to its first sentence and 200
  characters, at most 3 risks ("+N more on the review page" after them) and one line of at most 5 links labelled
  from their URL: "Release notes" (with the tag when there are several), "Migration guide", one "N advisories" for
  all GHSA links, "Issue #N", else the host. Only http(s) links are shown. The relevant changes and the full review
  stay on the approve page. In the plain-text part the links line carries `[n]` numbers that resolve in a "Links"
  list at the end.
- Waiting is one line per app from the structured hold: "too new, eligible Tue 1 Dec" (date in `USER_TIMEZONE`),
  "no release yet", "tag change, digest-only policy", or the first sentence of the model's hold.
- The results section shows each outcome in plain words ("upgraded and verified", "upgrade failed", ...). The store,
  logs and metrics keep the raw codes.
- Every advisor email (digest, urgent, could-not-run, failed deploy) ends with `advisor_sent_by()`: "Sent by the
  SRE agent's Upgrade Advisor (sre-agent on the infra VM). Weekly digest on Mondays; security fixes and failed
  deploys are emailed at once.", naming the configured `UPGRADE_ADVISOR_DIGEST_WEEKDAY`.
- Each entry names one container. An upgrade moves that container to a newer image.

Failures that stop a run (unreadable allowlist, store or batch failure after the reviews, email not sent,
unexpected exception) count as error runs and send an abort email naming the exception class; one container
failing does not stop the others. An error item shows our own cleaned message for `WudError`, `RegistryError` and
`ReleaseLookupError`, and only the class name for anything else.

### Security model

- The SRE host has its own Cloudflare Access application, whose AUD tag is `CF_ACCESS_AUD`. The Access JWT (RS256,
  audience and issuer checked, JWKS cached, refetch on unknown key at most once a minute) proves only a sign-in that
  the application's policy admitted, not who may deploy. Two further factors:
  the JWT email must be in `UPGRADE_ADVISOR_APPROVER_EMAILS` (compared trimmed, NFKC-normalised and case-folded on
  both sides; any non-ASCII address never matches, and non-ASCII configured entries are dropped with a startup
  warning), and the single-use token: 256-bit random, stored as a hash, consumed atomically, never logged.
- Access completes a fresh sign-in at `/cdn-cgi/access/authorized` on the application's **first** domain, not on the
  host the link named. So the SRE host must be that application's first domain. If a retired hostname stays first,
  every new sign-in ends on a dead name before the approval page loads; a browser that already holds a session
  never hits it. That happened in October 2026. Edit the application in place: a new one has a new AUD, and every
  approval fails until `CF_ACCESS_AUD` changes.
- The token travels only in the URL fragment and in POST bodies, never in a request URL, so no nginx, Traefik,
  uvicorn or Cloudflare log line (and so nothing in Loki) can hold it. uvicorn's access log still redacts a
  `?token=` value on these paths as defence in depth.
- The deploy capability is not an agent tool or an MCP tool (a static test enforces it).
- HTML is escaped everywhere, pages carry `no-store`, `no-referrer` and a strict CSP (no script anywhere except the
  launcher's one hash-pinned inline script). All HTTP reads are size-capped while
  streaming, redirects are limited, and the registry token realm must be https on the registry host, `auth.docker.io`
  or `ghcr.io`. Allowlist entries are validated (URL shapes, name patterns, context files under one root).

Two allowlist fields shape how an entry is matched and deployed. `release_tag_format` maps a GitHub release tag to the
image tag and takes exactly one replacement field, with no format spec or conversion: `{release}` is the release tag
as is (default), `{version}` is the tag without a leading `v` (`v3.7.9` becomes `3.7.9`; `2.5.8` is unchanged).
`wud_trigger` (default `deploy`, pattern `^[a-z0-9][a-z0-9-]{0,31}$`) names the WUD docker-compose trigger the approved
deploy posts to (`/api/containers/{id}/triggers/dockercompose/{wud_trigger}`), so hosts that already run an
auto-deploying WUD can use a second, advise-only trigger. `wud_url` may be a bare service hostname such as
`http://wud:3000`.

### Metrics

`sre_assistant_upgrade_runs_total{status}`, `sre_assistant_upgrade_verdicts_total{verdict}`,
`sre_assistant_upgrade_last_success_timestamp` (persisted by real runs, seeded at startup),
`sre_assistant_upgrade_deploys_total{outcome}`.

### Configuration

`UPGRADE_ADVISOR_CONFIG_PATH` (allowlist YAML), `UPGRADE_ADVISOR_DB_PATH` (SQLite), `UPGRADE_ADVISOR_CRON`,
`UPGRADE_ADVISOR_MIN_AGE_HOURS` (72), `UPGRADE_ADVISOR_BATCH_TTL_HOURS` (192), `UPGRADE_ADVISOR_DIGEST_WEEKDAY`
(`mon`), `UPGRADE_ADVISOR_PUBLIC_BASE_URL` (https, e.g. `https://sre.example.com/api`),
`UPGRADE_ADVISOR_VERIFY_DELAY_SECONDS` (300), `UPGRADE_ADVISOR_WUD_USERNAME`, `UPGRADE_ADVISOR_WUD_PASSWORD`,
`CF_ACCESS_TEAM_DOMAIN` (e.g. `team.example.cloudflareaccess.com`), `CF_ACCESS_AUD`,
`UPGRADE_ADVISOR_APPROVER_EMAILS` (comma-separated, e.g. `admin@example.com`), optional
`UPGRADE_ADVISOR_GITHUB_TOKEN`. Verification also uses `LOKI_URL` and the PBS settings when set. `.env.example` has
placeholders. `auto_deploy` in the allowlist is rejected for now.

## Incident explainer

Turns a resolved Gatus outage into a second Pushover push that says why the service went down and how it came back.
Gatus posts every alert transition to `POST /incidents/gatus` (bearer token, answered 202 at once). TRIGGERED opens
an incident in SQLite; RESOLVED closes it and starts one background job per incident (`src/incidents/job.py`): it
waits for the last logs to land, claims the incident (an atomic claim in the store guarantees at most one push),
collects a fixed evidence bundle (`evidence.py`: Gatus results, Docker events, container logs, restarts, Proxmox
tasks, logins, deploys; each source `ok`, `unavailable` with the reason, or `skipped`), asks the model (no tools,
through the shared `src/agent/llm.py:ask_text`; `INCIDENT_MODEL` with `LLM_PROVIDER=anthropic`, otherwise the
provider's configured model) for a JSON verdict (`verdict.py`), composes the push in code (`message.py`, times in
`USER_TIMEZONE`, at most 1024 characters, a `Missing:` line for unavailable sources) and sends it at priority 0 from
its own Pushover app (`pushover.py`). When the model fails the push still
goes out with plain facts and `Summary unavailable: <reason>`. At startup, incidents a restart left unfinished are
recovered in the background. `python -m src.incidents --dry-run` prints the bundle, verdict and push for a past
outage without sending. Optional: the endpoint answers 503 until `INCIDENT_WEBHOOK_TOKEN` and `INCIDENT_DB_PATH` are
set, and startup logs one warning naming the missing settings. Code: `src/incidents/`, endpoint
`src/api/incidents.py`. Counters `sre_assistant_incident_events_total{event, outcome}` and
`sre_assistant_incident_explanations_total{outcome}`. Details: [incident-explainer.md](incident-explainer.md).

## Image digest

One Pushover push for Grafana's three image rules ("Container image stale", "App update available", "NanoClaw update
available"), so that Grafana does not push them itself. `src/digests/`, scheduled in `src/report/scheduler.py` on
`IMAGE_DIGEST_CRON` (default `0 10 * * mon,thu`, Mondays and Thursdays at 10:00 in `USER_TIMEZONE`; empty = off). Every
schedule here reads weekday numbers as crontab does (0 and 7 Sunday, 1 Monday): `src/report/scheduler.py`
`cron_trigger` writes them as names first, because APScheduler counts from Monday = 0 and fired `1,4` on Tuesday
and Friday until 2026-12-08.

- `images.py` reads the rules API (`/api/prometheus/grafana/api/v1/rules`, the `grafana_alerts` client), matches the
  rules on uid (name as the fallback) and keeps their `Alerting` instances. The rules API reports evaluation state
  whatever Grafana does with the notifications, so muting the rules' own delivery does not hide them. Containers on
  the Upgrade Advisor allowlist are left out (they get a reviewed recommendation instead); an unreadable allowlist
  filters nothing and logs a warning. Days behind come from the rendered `summary` annotation.
- `job.py` sends only when something is firing and either the set changed since the last digest or the last one is
  7 or more days old. The set is a SHA-256 of the sorted identifying labels (Grafana's `__` internals and the folder
  left out), so growing days behind is not a change. State: one row in table `image_digest_state`, in the
  `INCIDENT_DB_PATH` file (`store.py`), written only after Pushover accepted the push.
- `message.py` builds the push: title like `Images: 9 behind, 1 update, NanoClaw 2026.11.0`, one line per item
  (stale images oldest first), at most 1024 characters with `+N more on the dashboard` when cut, a link to the Image
  Freshness dashboard, and the `src/provenance.py` source line last, never cut.
- Sent through the incident explainer's Pushover app (`src/incidents/pushover.py`). Not scheduled, with a warning,
  unless Grafana, Pushover and `INCIDENT_DB_PATH` are set.
- `make image-digest` (`python -m src.digests --dry-run`) prints the decision and the push; it sends and records
  nothing. Metrics: `sre_assistant_image_digest_runs_total{status}` (sent, skipped, error) and
  `sre_assistant_image_digest_last_success_timestamp` (seeded from the store at startup).

## Accounts and sign-in

The web UI's routes (`/ask*`, `/conversations*`, `/report`) need a signed-in account; `/health` stays
open and `/mcp` keeps its own Access check. Accounts, hashed session tokens and the login lockout live
in a SQLite store at `AUTH_DB_PATH` (`src/auth/`), and `src/api/auth.py` adds `/auth/login`,
`/auth/logout`, `/auth/me` and the `require_account` dependency. Without `AUTH_DB_PATH` those routes
answer 503. Writes must carry an `Origin` in `AUTH_PUBLIC_ORIGINS`. The FastAPI docs routes answer
404 unless `API_DOCS_ENABLED`. Details, the lockout trade-off and the account CLI:
[auth.md](auth.md).

The public demo (`DEMO_ENABLED`, `src/agent/demo.py`) lets anonymous visitors ask questions of a made-up
homelab. `POST /auth/demo` starts a demo session that `/ask`, `/ask/stream` and `/auth/me` admit and every other
route refuses (403). Its own agent, a demo view of the settings and an outbound guard keep it on the fixture
server, with daily caps before any model call. The fixture server (`src/demo_fixture/`) answers from a made-up
homelab, with its own Prometheus and Loki fed made-up data: [demo.md](demo.md).

## Configuration

Settings are loaded from environment variables via `pydantic-settings`. The `Settings` class in `src/config.py` defines
all configuration with sensible defaults. Optional integrations (TrueNAS, Loki, Proxmox VE, PBS, Memory Store) default to
empty strings, which disables their tools.

### Conversation History Persistence

Each conversation turn (user message + assistant response) is saved to a JSON file under `/app/conversations`,
using a unified turn-based format shared by both LangGraph and SDK agent paths. The UI sidebar browses these files,
and past conversations can be resumed in a fresh session.

- **File format:** `{datetime}_{session_id}.json` with unified schema (`session_id`, `title`, `created_at`,
  `updated_at`, `turn_count`, `model`, `provider`, `owner`, `turns[]`). Tool calls are not preserved in `turns`.
- **Ownership:** `owner` is the web UI account that started the conversation; the web UI's routes and `/ask*` see
  only that account's files ([conversation-history.md](conversation-history.md), "Ownership").
- **Append-per-turn:** each call to `save_turn()` loads the file, appends one turn, re-writes atomically.
- **Atomic writes:** `tempfile.mkstemp()` + `os.replace()` to avoid partial files on crash.
- **Error-safe:** all errors are logged and swallowed.
- **Migration:** `migrate_history_files()` runs once at FastAPI startup to convert legacy formats (old
  LangGraph `messages` array, old SDK `provider: "sdk"`) to the unified format.
- **Resume:** both paths load prior turns on cold start. The LangGraph path injects them as
  `HumanMessage`/`AIMessage` when its checkpointer is empty; the SDK path stuffs them into the prompt via
  `format_history_as_prompt`.

API endpoints (`GET /conversations`, `GET /conversations/{id}`, `DELETE`, `PATCH`) expose this store to the UI.
See `docs/conversation-history.md` for the complete schema, resume semantics, and endpoint reference.

In Docker, `CONVERSATION_HISTORY_HOST_DIR` from the host `.env` is bind-mounted to `/app/conversations` inside the
container. The app always writes to `/app/conversations` — the host path is purely a deployment concern.

## Deployment

### Where it runs

`sre-agent` runs as a Docker container on the infra VM on Proxmox, managed by the
[home-server](https://github.com/johnmathews/home-server) Ansible project like the other homelab services. That
project owns the production compose file, the `.env` and the routing. The `docker-compose.yml` in this repository is
the standalone version.

### How a change reaches production

1. A push to `main` runs the CI `check` job (`.github/workflows/ci.yml`): lint, typecheck, and the tests under the
   coverage floor. A `changes` job decides which images the push touches: the server's files (`src/`, `scripts/`,
   `runbooks/`, `pyproject.toml`, `uv.lock`, `Dockerfile`, `.dockerignore`) or `web/`. Changing the workflow file
   counts as both.
2. The `build` job runs on a push that touched the server's files, and only after `check` passes. It builds the image, then
   `scripts/smoke_image.sh` runs it with dummy config and checks `/health`, the `/mcp` `initialize` and `tools/list`
   (at least 10 tools) and the SDK's bundled `claude --version`. Then it pushes `ghcr.io/johnmathews/sre-agent:latest`
   and `:sha-<commit>`.
3. What's Up Docker (WUD) on the home server sees the new `:latest` digest and redeploys `sre-agent` within about a
   minute.
4. While the container restarts, `/mcp` is down for about 20 s and clients get a Cloudflare 502 (home-server #426).

`make smoke` runs the same image check locally.

The web UI follows the same pattern: a push that touched `web/` runs `web-test` (typecheck, ESLint and Playwright), then
`web-build` pushes `ghcr.io/johnmathews/sre-webapp:latest` and `:sha-<commit>` from `web/`, and WUD redeploys
`sre-webapp`. A UI-only push does not restart the server, so `/mcp` stays up.

A separate `audit` job checks both dependency trees for known advisories on every push and pull request. Neither
image waits for it, so an advisory published upstream does not hold back a deploy (`docs/dependencies.md`).

### Request path

- MCP clients call `https://<sre-mcp-host>/mcp`. Cloudflare Access admits the caller, then Cloudflare Tunnel carries
  the request to `cloudflared` (in its own LXC), which forwards it to the port `sre-agent` publishes on the infra VM.
  The in-app [Access check](#access-check) runs next.
- The same published port is reachable from the LAN without the tunnel (see [Security](#security)).
- The other public hostnames, the webapp's included, also go through the tunnel, with Traefik providing HTTPS.
- The containers share a Docker bridge network and reach Prometheus, Grafana, Loki, Proxmox VE, PBS and TrueNAS on
  the LAN.

### Sensitive Data Strategy

This is a **public repository**. The homelab runbooks contain real infrastructure details (IPs, hostnames, SSH
usernames, service topology) that the RAG agent needs for useful answers. The deployment strategy handles this tension:

1. **Homelab runbooks** live in the private home-server repo (`roles/infra_vm/files/sre-runbooks/`, moved 2026-12-05,
   #39). Ansible copies them to the infra VM and mounts them read-only into `sre-agent`, and `EXTRA_DOCS_DIRS` adds
   them to the index. This repo's `runbooks/` keeps only the runbooks about sre-agent itself, and
   `tests/test_no_lan_addresses.py` scans it like every other tracked file. Git history still holds the old addresses.
2. **Ansible templates** — at deploy time, Ansible can template runbooks from inventory variables if sanitization is
   needed later
3. **`.env` file** — generated by Ansible from `templates/env.j2` with vault-encrypted secrets, never committed
4. **`docker-compose.yml`** — templated by Ansible to inject correct image tags, volume mounts, and network config
5. **OAuth token refresh** — `src/agent/oauth_refresh.py` auto-refreshes expired OAuth access tokens before each SDK
   query and on a 15-minute background timer, so credentials stay valid without manual intervention, and a dead
   refresh token shows up in `sre_assistant_claude_credentials_healthy` before a user hits it

### Container Architecture

One Docker image (multi-stage build, `python:3.13-slim`) runs both `sre-ingest` and `sre-agent`. The web UI has its
own image, built from `web/` (Node build stage, nginx runtime). The `docker-compose.yml` overrides the command per service:

```
docker-compose.yml
  |
  +-- sre-ingest (one-shot, "setup" profile)
  |     CMD: python -m scripts.ingest_runbooks
  |     Volumes: chroma_data:/app/.chroma_db
  |     Run manually before first use and after runbook changes
  |
  +-- sre-agent (FastAPI backend)
  |     CMD: uvicorn src.api.main:app --host 0.0.0.0 --port 8000
  |     Port: 8000
  |     Volumes: chroma_data:/app/.chroma_db, ${CONVERSATION_HISTORY_HOST_DIR}:/app/conversations,
  |              ~/.claude:/app/.claude (rw — for OAuth token auto-refresh)
  |     Env: CLAUDE_CONFIG_DIR=/app/.claude, HOME=/app
  |     restart: unless-stopped
  |
  +-- sre-webapp (Vue 3 SPA frontend, its own image)
        Build: web/ (or image: ghcr.io/johnmathews/sre-webapp:latest)
        Port: 8080 -> 80
        Env: API_UPSTREAM=http://sre-agent:8000
        restart: unless-stopped, starts after api is healthy
        See: docs/web/deployment.md
```

`sre-agent` keeps the runbook index current by itself: it checks at startup and every
`RUNBOOK_INDEX_CHECK_INTERVAL_S`, and rebuilds in the background when the runbooks differ (see [RAG Retrieval](#rag-retrieval) above).
The `sre-ingest` service is under the `setup` profile, so `docker compose up` skips it. It is optional: run
`docker compose run --rm sre-ingest` to rebuild now rather than at the next check. It runs as `LLM_PROVIDER=openai`
whatever `.env` says, so it needs only `OPENAI_API_KEY`. It builds a new collection and switches to it only once the
build succeeded, so a settings or key error leaves the live index in place, and the running `sre-agent` serves the new
collection without a restart. `runbooks/rebuilding-the-vector-store.md` has the details.

Both services run as uid/gid **1001:1001** (baked into the image via `USER 1001:1001` in the Dockerfile). They share
the `chroma_data` volume, so matching uids matter: chromadb 1.x opens the persisted sqlite read-write even on read paths
(WAL/journal), so if `sre-ingest` writes the volume as a different uid than `sre-agent`, the runtime fails with
`"attempt to write a readonly database"` and the langchain wrapper surfaces a misleading "tenant default_tenant" error.
If you ever need to migrate from a root-owned volume, run `chown -R 1001:1001` on the host volume mountpoint and then
re-ingest.

See the [README — Deploying with Docker](../readme.md#deploying-with-docker) for full setup instructions including how to
merge into an existing compose stack.

### Secrets Management

All secrets live in Ansible Vault, like the rest of the homelab:

| Secret                          | Source        | Injected Via    |
| ------------------------------- | ------------- | --------------- |
| `OPENAI_API_KEY`                | Ansible Vault | `.env` template |
| `ANTHROPIC_API_KEY`             | Ansible Vault | `.env` template |
| `GRAFANA_SERVICE_ACCOUNT_TOKEN` | Ansible Vault | `.env` template |
| `PROXMOX_API_TOKEN`             | Ansible Vault | `.env` template |
| `PBS_API_TOKEN`                 | Ansible Vault | `.env` template |
| `TRUENAS_API_KEY`               | Ansible Vault | `.env` template |

### RAG Document Sources

The vector store is built from multiple directories configured via `EXTRA_DOCS_DIRS`:

- `runbooks/` — bundled in this repo: the runbooks about sre-agent itself (the index, stream failures)
- The homelab runbooks — in the private home-server repo, mounted at `/app/homelab-runbooks` on the infra VM (#39)
- External documentation directories — referenced by absolute path on the host, mounted read-only into `sre-agent`
  (and into `sre-ingest`, if you run it)

Indexing is read-only towards the sources: `sre-agent`'s check loop and `sre-ingest` read `.md` files via
`Path.read_text()` and write only to the Chroma directory (`.chroma_db/`, the `chroma_data` volume in Docker).
