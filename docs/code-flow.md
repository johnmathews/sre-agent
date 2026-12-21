# Code Flow

## Request Lifecycle

Two kinds of request reach the app. An MCP client calls one tool on `/mcp`, and the client's own model does the
reasoning. A question on `/ask` or `/ask/stream` runs the chat agent, which picks the tools itself. Both run the
same tools from the registry (see [Tool Registration](#tool-registration)).

### MCP request

`/mcp` carries JSON-RPC over Streamable HTTP in stateless mode: `initialize`, `tools/list` and `tools/call`. A
`tools/call` runs this path:

```
POST /mcp
  -> TrailingSlashForMCP: /mcp -> /mcp/ (no 307 redirect: some MCP clients do not follow one)
  -> MCPDispatch (src/api/main.py) -> app.state.mcp_app
       # 503 {"error": "MCP server not started"} outside the lifespan
  -> McpAccessCheck (src/api/mcp_access.py, MCP_ACCESS_MODE)
       -> sre_assistant_mcp_http_requests_total{client, access}.inc()   # every HTTP request, not only tool calls
       -> request.state.mcp_client (+ mcp_identity_ref when the JWT verifies)
       # enforce: 403 without a valid Access JWT; enforce with no AUD or team domain: 503
  -> FastMCP transport
  -> ToolCallObserver.on_call_tool (src/api/mcp_server.py)   # starts the timer, reads the client label
       -> RegistryTool.run(arguments)
            -> run_tool(spec, arguments) (src/agent/tool_registry.py)
                 # unknown argument name -> InvalidToolArguments listing the accepted names
                 # args_schema.model_validate fails -> InvalidToolArguments naming each field
                 -> the tool's coroutine (a sync tool runs in a worker thread)
            # ToolException -> ToolError: an isError result with the tool's message
       # an unknown tool name raises NotFoundError inside FastMCP
       -> observe_tool_call(source="mcp", client, outcome, ...)   # one tool_call line + tool metrics
  -> a text result (no output schema), or an isError result
```

`ToolCallObserver` re-raises every exception after recording it, so the client sees the same error it would without
the observer. The log line, the outcomes and the access modes are in
[architecture.md](architecture.md#tool-call-log-line).

### Chat request

The numbered steps below follow a question through the chat agent.

### 1. HTTP Request

A user question arrives via one of four interfaces:

- **FastAPI** — `POST /ask` with JSON body `{"question": "...", "session_id": "..."}` (`src/api/main.py`)
- **FastAPI (streaming)** — `POST /ask/stream` with the same JSON body, returns Server-Sent Events (`src/api/main.py`)
- **Web UI** — chat input calls `/ask/stream` SSE endpoint for live tool progress (`web/src/api/stream.ts`; see
  [web/api-integration.md](web/api-integration.md))
- **CLI** — interactive REPL calls the agent directly (`src/cli.py`)

### 2. Agent Invocation

The agent is built once at startup via `build_agent()` and stored in `app.state.agent` as an `SREAgent` dataclass.
`build_agent()` detects `LLM_PROVIDER` and constructs either an SDK agent (Anthropic) or LangGraph agent (OpenAI).

**OpenAI / LangGraph path:**
```
src/api/main.py::ask()
  -> invoke_agent(SREAgent, message, session_id)
    -> _invoke_langgraph_agent(agent.langgraph_agent, ...)
      -> agent.ainvoke({"messages": [HumanMessage(content=message)]}, config)
```

**Anthropic / SDK path:**
```
src/api/main.py::ask()
  -> invoke_agent(SREAgent, message, session_id)
    -> invoke_sdk_agent(agent.sdk_options, message, session_id)
      -> ensure_valid_token()  # refresh OAuth access token if expired
      -> _rebuild_options(...)  # fresh system prompt; isolated_options keeps the CLI off the host's setup
      -> query(prompt=full_prompt, options=options)  # claude-agent-sdk
           -> SdkRequestTrace.observe(msg)  # each message: sdk_init line, sdk_call lines, docs MCP tool_call lines
      -> SdkRequestTrace.finish()           # last sdk_call line + one sdk_request line, also on failure
```

`stream_sdk_agent()` runs the same trace in its loop. The lines are described in
[architecture.md](architecture.md#sdk-call-and-request-lines). Its options carry `include_partial_messages=True` (set
by `build_sdk_options`, except for the demo), so its `query()` also yields `StreamEvent`s, the raw API stream events
(see [Streaming Flow](#streaming-flow-sse)). The trace keys each call on its message id, so the blocks of one
response make one `sdk_call` line, whatever arrives between them (tool results, rate-limit events, stream events). It
reads two stream events: `message_start` names the call being streamed, and that call's `message_delta` carries the
final `output` count. `invoke_sdk_agent()` leaves the option out of its rebuilt options, since it returns only the
final text, so its `sdk_call` lines show `output=-`.

The same `ensure_valid_token()` also runs from a background task, `oauth_refresh.keep_fresh()`, which the FastAPI
lifespan starts when `LLM_PROVIDER=anthropic`. It runs every `CLAUDE_CREDENTIALS_CHECK_INTERVAL_S` (default 900 s),
whether or not anyone is asking questions.

The SDK path uses an in-process MCP server (`src/agent/mcp_tools.py`) built from the tool registry, so it runs the
same LangChain tool functions with the same validation as `/mcp` (see [Tool Registration](#tool-registration)). The
system prompt is built fresh each call with current timestamps and `mcp__sre__` tool name prefixes. Conversation
history is injected into the prompt (context stuffing) since each `query()` call is stateless.

For both paths, `invoke_agent()` and `stream_agent()` dispatch based on `SREAgent.provider`.

### Streaming Flow (SSE)

`stream_agent()` uses LangGraph's `astream_events(version="v2")` filtered to `tool` and `chat_model` event types. It
yields structured dicts as events:

| Event type   | When emitted                        | Content                                      |
| ------------ | ----------------------------------- | --------------------------------------------- |
| `status`     | Each phase; SDK path: model text that is not the streamed answer (see below) | "Thinking...", "Let me check..." |
| `tool_start` | Tool execution begins               | Human-readable label + input summary          |
| `tool_end`   | Tool execution completes; SDK path: when that tool's result arrives | The label (LangGraph path: label + " — done") |
| `answer_delta` | SDK path: the model writes text   | The new chunk of text                         |
| `answer_reset` | SDK path: a tool use, or the next API call, starts after streamed text | Empty      |
| `answer`     | Final AI response (no tool_calls)   | Response text + session_id                    |
| `error`      | Unrecoverable error                 | Error message                                 |

`tool_start` and `tool_end` also carry `tool_name` (the short tool name) and `tool_id`, which is the same on one tool's
start and end: the `ToolUseBlock` id on the SDK path, LangChain's `run_id` on the LangGraph path (the one id both its
`on_tool_start` and `on_tool_end` events have; the tool-call id is only on the end's `ToolMessage`). The LangGraph path
leaves `tool_id` out when an event has no `run_id`. Two parallel calls of one tool share a name and a label, so the UI
pairs a start with its end by `tool_id` to time each tool ([web/api-integration.md](web/api-integration.md#tool-durations)).

The web UI consumes these events via a `fetch()` + `ReadableStream` parser, rendering a live checklist of tool calls
with progress indicators, the answer's text as it is written, then the final answer.

**Streamed answer text (SDK path).** `stream_sdk_agent()` turns each `StreamEvent` whose raw event is a
`content_block_delta` with a `text_delta` into an `answer_delta` event. Whether a text block is the answer or a preamble
to a tool call ("Let me check...") is known only once it ends, so every text block streams. When a `content_block_start`
of a `tool_use` block arrives after streamed text, an `answer_reset` withdraws it; the `ToolUseBlock` in the finished
`AssistantMessage` sends one too if no such event came. A `message_start` after streamed text withdraws it as well:
text a response wrote after its tool use is not the answer, and the next API call would otherwise append to it. Right after each `answer_reset` comes a `status` with the
withdrawn text's first line (up to 120 characters), so the preamble still shows as a status line, after it leaves the
answer bubble. A finished `TextBlock` becomes a `status` only when its text was not streamed: the streamed answer is
never repeated as a status line. Runs that stream no text (the demo, or partial messages off) get a `status` from
each finished `TextBlock` as before; the demo's is always `DEMO_STATUS_MESSAGE`. `StreamEvent`s are not whole
messages: they end no tool and stay out of the message list that metrics and post-response actions read. The closing
`answer` carries the full text (the result message's, plus any incident suggestion) and is the source of truth: the UI
replaces the streamed text with it. Events from a subagent (`parent_tool_use_id` set) are skipped, and the demo streams
no model text, as it shows none while it works. The LangGraph path sends no deltas. The UI side is in
[web/api-integration.md](web/api-integration.md#streamed-answer-text).

**Tool ends (SDK path).** Each `ToolUseBlock` is pending under its tool-use id until a `UserMessage` carries a
`ToolResultBlock` with that `tool_use_id` (an error result too); that tool's `tool_end` goes out then, in the order the
results arrive. No other message ends a tool. This matters for parallel calls: the CLI sends one `AssistantMessage` per
block and runs a tool as soon as its block is complete, so tool B's block, a `RateLimitEvent` or a status
`SystemMessage` can arrive before tool A has run. A tool that never gets a result ends after the stream, with its
`tool_id` too.

### Structured error events

On failure, `stream_sdk_agent` calls `agent_errors.classify_agent_failure`,
which maps the exception to a stable `reason` code using
`oauth_refresh.get_token_health()`:

- `llm_auth_failed` — the OAuth credential was rejected (`invalid_grant`) or is
  otherwise unhealthy; an operator must re-authenticate on the host and restart.
- `agent_no_answer` — generic fallback; retrying is usually safe.

The emitted SSE `error` event carries `content` (operator-facing message),
`reason` (machine code), and `detail` (raw cause). `sre_assistant_agent_errors_total{reason}`
counts each; alert on `reason="llm_auth_failed"`.

### 3. Tool Selection

LangGraph's `create_agent` compiles the LLM + tools into a graph. The LLM:

1. Reads the system prompt (which includes the tool selection guide, current date/time, and Prometheus retention limit)
2. Examines the user's question
3. Decides which tool(s) to call (or responds directly)
4. Calls tools, reads results, and reasons about the response

### 4. Tool Execution

Each tool follows the same pattern:

```python
@tool("tool_name", args_schema=InputSchema)
async def tool_name(param: str) -> str:
    # 1. Guard: check if service is configured
    # 2. Build HTTP request (URL, headers, params)
    # 3. Make async httpx request with timeout
    # 4. Handle errors (ConnectError, Timeout, HTTPStatusError)
    # 5. Format response data into readable string
    # 6. Return formatted string to LLM
```

### 5. Response Formatting

Tool results are formatted into human-readable strings (not raw JSON) so the LLM can reason about them effectively. The
LLM composes a final answer from tool results and its knowledge.

### 6. Conversation Persistence

After `ainvoke()` returns, the user question and final assistant response are each saved as a turn to a JSON
file in `/app/conversations`, using the unified turn-based format:

```
result = agent.ainvoke(...)
messages = result["messages"]
response_text = extract final AIMessage text
  -> save_turn(history_dir, session_id, "user", message, model, "openai")
  -> save_turn(history_dir, session_id, "assistant", response_text, model, "openai")
       -> load existing file (if any), append turn, bump updated_at/turn_count
       -> set title from first user message (truncated to 60 chars) on first turn only
       -> atomic write: tempfile.mkstemp() + os.replace()
       -> errors logged and swallowed (never crashes the request)
```

Tool calls and tool responses are NOT persisted in `turns[]` — they live only in LangGraph's in-process
checkpointer. If the agent entered the error recovery path (corrupted tool-call history), the fresh session
ID is used for the saved file, not the original session ID.

Before `ainvoke()`, if the LangGraph checkpointer is empty for this `thread_id`, prior turns are loaded from
the file via `load_turns_as_langchain_messages()` and prepended to the input, enabling resume after process
restart.

See `docs/conversation-history.md` for the full schema, API endpoints, and UI sidebar details.

### 7. Post-Response Actions

After extracting the response text, `invoke_agent()` runs `_post_response_actions()` (best-effort, never crashes):

```
_post_response_actions(messages, question, response_text)
  -> extract tool names from AIMessage.tool_calls
  -> save_query_pattern(question, tool_names)  # memory store
  -> cleanup_old_query_patterns(keep=100)       # prevent unbounded growth
  -> detect_incident_suggestion(tool_names, response_text)
       -> if investigation tools used AND outcome keywords found:
          append suggestion to record incident
```

### 8. Response Return

```
agent.ainvoke() returns {"messages": [...]}
  -> invoke_agent extracts last AIMessage.content
    -> FastAPI returns AskResponse(response=..., session_id=...)
```

## Tool Registration

Every tool is listed once in `TOOL_SPECS` in `src/agent/tool_registry.py`. A `ToolSpec` holds the LangChain tool, the
setting that enables it (`enabled(settings)`), its progress label, its group (for logging), whether it only reads
(`read_only`) or reaches a remote system (`open_world`), and the surfaces it belongs to (`"mcp"`, `"agent"`). The
tool modules are imported unconditionally, so a module that fails to import fails startup instead of silently
dropping its tools.

The registry's helpers:

- `enabled_specs(settings, surface, exclude=...)` returns the enabled specs in registry order, and logs each
  disabled group once at INFO with the tools and the reason (for example `PROXMOX_URL not set`).
- `input_schema(spec)` is the tool's `args_schema` as JSON Schema, minus Pydantic's titles. It keeps every
  parameter's description and limits.
- `run_tool(spec, arguments)` validates with `args_schema.model_validate`, then calls the raw function (the
  coroutine, or the sync function in a worker thread). It does not use `ainvoke`, because `handle_tool_error=True`
  would turn a `ToolException` into a success string. Invalid arguments raise `ToolError("Invalid arguments for
  <tool>: <field>: <message>; ...")`; a `ToolException` propagates unchanged.
- `tool_label(name)` is the human-readable progress label.

`/mcp` is built from it: `src/api/mcp_server.py::build_fastmcp_server()` adds one `RegistryTool` (a
`fastmcp.tools.Tool` subclass) per spec in `enabled_specs(settings, "mcp")`, with the spec's input schema,
`output_schema=None` and MCP annotations (`readOnlyHint`, and for `memory_record_incident` `destructiveHint` and
`idempotentHint` false). Its `run()` calls `run_tool` and turns a `ToolException` into a `ToolError`, so the client
gets an `isError` result with the tool's message. The contract `/mcp` presents (names, parameters, defaults, limits,
annotations) is pinned by `tests/snapshots/mcp_tools_contract.json`.

Both agent paths are built from the registry's `"agent"` surface, which is the `"mcp"` surface minus the two
conversation tools:

- **LangGraph (OpenAI):** `src/agent/agent.py::_get_tools()` returns the specs' LangChain tools.
- **Claude Agent SDK (Anthropic):** `src/agent/mcp_tools.py::build_mcp_server()` adds one `SdkMcpTool` per spec
  to the in-process `sre` server, with the same input schema `/mcp` serves. Its handler calls `run_tool`, so the
  agent gets the same validation as `/mcp` (unknown argument names refused, limits enforced). A `ToolError` or
  `ToolException` becomes an `is_error` result with the message; any other exception is logged with its traceback
  and becomes an `is_error` result naming the exception class.

`build_agent(exclude=...)` passes `exclude` through to `enabled_specs` on both paths. The eval runner uses it to leave
out `runbook_search`, which needs a vector store on disk.

The progress labels in `tool_start` and `tool_end` events come from `tool_label(name)` on both paths. The SDK path's
system prompt rewrites each agent-surface tool name to its `mcp__sre__` form with a pattern built from the registry.

The enabling conditions:

```
Always enabled:
  - get_current_time, runbook_search (a missing vector store is reported when it is called)
  - prometheus_search_metrics, prometheus_instant_query, prometheus_range_query, scrape_targets, container_status
  - grafana_get_alerts, grafana_get_alert_rules
  - grafana_get_dashboard, grafana_search_dashboards
  - upgrade_status (UPGRADE_ADVISOR_DB_PATH adds verdicts), service_health (LOKI_URL adds the error count)

Conditional (config-dependent):
  - truenas_* tools  (if TRUENAS_URL is set)
  - hdd_power_status (if TRUENAS_URL and PROMETHEUS_URL are set)
  - loki_* tools     (if LOKI_URL is set)
  - proxmox_* tools  (if PROXMOX_URL is set)
  - pbs_* tools      (if PBS_URL is set)
  - memory_* tools   (if MEMORY_DB_PATH is set)
  - sre_agent_list_conversations, sre_agent_get_conversation (if CONVERSATION_HISTORY_DIR is set; /mcp only)
```

### Adding a tool

1. Write the tool as a LangChain `@tool` with a Pydantic `args_schema`. Give every field a description and its limits,
   and raise `ToolException` with a readable message on failure.
2. Add a `ToolSpec` to `TOOL_SPECS` with its enabling condition, label and group. Pass `read_only=False` for a tool
   that writes, `open_world=False` for one that reads only local state, and `surfaces=MCP_ONLY` to keep it off the
   agent. If the module imports `get_settings`, add its patch site to `mock_settings` in `tests/conftest.py`.
3. Add the name to `EXPECTED_NAMES` in `tests/test_tool_registry.py`.
4. Add a `### <name>` section under its group in [tool-reference.md](tool-reference.md) and bump the count at the top.
   `tests/test_docs_tool_reference.py` fails until both match the registry.
5. Regenerate the `/mcp` contract snapshot:
   `UPDATE_MCP_SNAPSHOT=1 uv run pytest tests/test_mcp_server_integration.py -k test_mcp_contract_matches_snapshot`.

`/mcp`, both agent paths, the progress labels, the `tool_call` line and the metrics all pick the tool up from the
registry. Nothing else needs an edit.

## Settings Loading

`src/config.py::Settings` uses `pydantic-settings` to load from environment variables and `.env`:

```
get_settings() -> Settings()  [cached via @lru_cache]
  1. Reads .env file
  2. Validates required fields (prometheus_url, grafana_url, grafana_service_account_token)
  3. Validates provider-specific keys (openai_api_key if LLM_PROVIDER=openai, anthropic_api_key if anthropic)
  4. Optional fields default to empty string (truenas_url, loki_url, proxmox_url, pbs_url, smtp_host, etc.)
  5. Returns singleton Settings instance
```

Each tool module imports `get_settings` independently. In tests, `conftest.py::mock_settings` patches `get_settings` at
every import site listed in its `patch_sites` (42 on 2026-11-11).

### Provider Selection

`LLM_PROVIDER` selects which LLM backend to use:

```
LLM_PROVIDER=openai     → OPENAI_API_KEY required, uses ChatOpenAI
LLM_PROVIDER=anthropic  → ANTHROPIC_API_KEY required, uses ChatAnthropic
```

The factory function `src/agent/llm.py::create_llm()` centralises LLM instantiation for `build_agent()` (openai path),
`_generate_narrative()` (report generator) and `ask_text()`. The eval judge (`src/eval/judge.py::judge_answer()`) is the
exception: on openai it builds its own `ChatOpenAI`, and on anthropic it asks Claude through the Agent SDK's `query()`
with no tools, on the Claude Code login, so it never uses `ANTHROPIC_API_KEY` (#78). Both providers share the same `MetricsCallbackHandler` — Claude models populate `llm_output` with
`token_usage` and `model_name` in the same format as OpenAI, so cost tracking works automatically.

### Anthropic OAuth Token Handling

When `ANTHROPIC_API_KEY` starts with `sk-ant-oat`, `create_anthropic_chat()` activates OAuth mode:

```
create_anthropic_chat(api_key, model, temperature, max_tokens)
  1. Detect OAuth prefix → set default_headers:
     - Authorization: Bearer {token}
     - anthropic-beta: claude-code-20250219,oauth-2025-04-20
     - user-agent: claude-cli/2.1.62
     - x-app: cli
  2. Construct ChatAnthropic with a placeholder api_key + those headers.
     The SDK (anthropic 2.x) merges custom headers last, so the token's
     Authorization wins over the placeholder's; it sends no X-Api-Key.
     The placeholder keeps the SDK off ANTHROPIC_API_KEY and ambient credentials.
```

`build_agent()` also prepends `"You are Claude Code, Anthropic's official CLI for Claude."` to the system prompt when
OAuth is detected. Regular API keys (`sk-ant-api03-*`) skip all of this and pass the key directly.

`create_anthropic_chat()` sends `temperature` only to models that accept it (`accepts_sampling_params()`: Claude 3.x
and Claude 4 up to 4.6). Claude 4.7 and later, including `claude-sonnet-5-5`, answer a request carrying `temperature`
with a 400 ("`temperature` is deprecated for this model"), so for those, and for any model not on that list, the
parameter is left out.

### Shared no-tools call

`src/agent/llm.py::ask_text(system, prompt, *, model_override=None, budget_s=120)` is the one-shot call used by the
Upgrade Advisor review (`src/upgrades/review.py`) and the incident verdict (`src/incidents/verdict.py`, budget 60 s;
`model_override=INCIDENT_MODEL` only with `LLM_PROVIDER=anthropic`, otherwise no override, so the provider's configured
model answers). It applies the same OAuth system prefix (`CLAUDE_CODE_SYSTEM_PREFIX`), calls
`create_llm(..., temperature=0)` (dropped for models that reject it, above), and retries rate limits, 5xx, network errors and timeouts
(`_is_retryable_llm_error`, also used by the report narrative) with doubling backoff from 15 s until the budget runs
out; any other error is raised at once. Each attempt times out after the remaining budget, at least 10 s.

## Metrics Flow

Self-instrumentation metrics are collected at three levels: the HTTP request (`/ask`, `/report`), the tool call (every
surface) and the LLM call (agent paths).

### Request level (FastAPI)

```
POST /ask (and POST /ask/stream)
  -> REQUESTS_IN_PROGRESS.inc()
  -> start = time.monotonic()
  -> invoke_agent(...) or stream_agent(...)
  -> REQUEST_DURATION.observe(elapsed)
  -> REQUESTS_TOTAL.labels(status="success"|"error").inc()
  -> REQUESTS_IN_PROGRESS.dec()  (in finally block — always runs)
```

On error, both the error counter and duration histogram are recorded _before_ the HTTPException is raised, so failed
requests are fully instrumented.

### Tool call level (every surface)

`observe_tool_call` (`src/observability/tool_calls.py`) is the only writer of the tool metrics and the `tool_call` log
line. Four callers feed it:

```
/mcp            ToolCallObserver.on_call_tool  (FastMCP middleware, src/api/mcp_server.py)   source=mcp, client=<label>
SDK agent       the sre server's tool handler  (src/agent/mcp_tools.py)                     source=agent, client=agent
SDK agent       SdkRequestTrace, docs MCP only  (src/observability/sdk_metrics.py)           source=agent, client=agent
LangGraph agent MetricsCallbackHandler          (src/observability/callbacks.py)             source=agent, client=agent

observe_tool_call(tool, source, client, outcome, error_class, error, duration_s, result_chars, arguments, identity_ref)
  -> TOOL_CALLS_TOTAL.labels(tool_name, status=outcome, source, client).inc()   # tool_name "unknown" for unknown_tool
  -> TOOL_CALL_DURATION.labels(tool_name, source).observe(duration_s)
  -> TOOL_RESULT_CHARS.labels(tool_name, source).observe(result_chars)         # successful calls only
  -> one "tool_call ..." line (INFO; ERROR with the traceback for outcome "internal")
```

`SdkRequestTrace` times each `mcp__docs__*` tool use from its `ToolUseBlock` (in an `AssistantMessage`) to the
`ToolResultBlock` with the same `tool_use_id` (in the next `UserMessage`). It skips `mcp__sre__*` uses, which their
handler already observes.

On `/mcp`, `McpAccessCheck` also counts each HTTP request in `sre_assistant_mcp_http_requests_total{client, access}`
before the transport runs.

### Agent level (LangChain callback handler)

The `MetricsCallbackHandler` (`src/observability/callbacks.py`) captures tool-call and LLM metrics from _inside_
LangGraph's execution loop.

#### Why callbacks instead of decorating tools?

LangGraph runs an internal agentic loop: the LLM decides to call a tool → the tool runs → the result is fed back → the
LLM decides whether to call another tool or respond. This loop is invisible to FastAPI middleware, which only sees the
outer HTTP request. Three alternative approaches were considered:

1. **Decorating each tool function** — requires modifying every `@tool` definition and remembering to decorate new tools.
   Fragile and repetitive.
2. **FastAPI middleware** — can time the overall request but cannot see individual tool calls or LLM invocations inside
   the agent loop.
3. **LangChain callbacks** (chosen) — `BaseCallbackHandler` is invoked automatically by LangGraph at each lifecycle
   event. Zero changes to tool code. New tools are automatically instrumented. Works inside the agent's internal loop.

#### Lifecycle

A fresh `MetricsCallbackHandler` instance is created per request in `invoke_agent()` and injected via
`config["callbacks"]`. The handler instance is request-scoped (its `_start_times` dict is private), but all
counter/histogram writes target the module-level Prometheus singletons in `metrics.py`.

```
invoke_agent(agent, message, session_id)
  -> metrics_cb = MetricsCallbackHandler()
  -> config = {"configurable": {"thread_id": session_id}, "callbacks": [metrics_cb]}
  -> agent.ainvoke({"messages": [...]}, config)
```

During execution, LangGraph calls the handler at these points:

**Tool lifecycle:**

```
on_tool_start(serialized, input_str, run_id, inputs)
  -> stores run_id → (time.monotonic(), tool_name, arguments) in _start_times dict

on_tool_end(output, run_id)
  -> pops run_id from _start_times
  -> output.status == "error" (handle_tool_error turned a ToolException into a ToolMessage)
       -> observe_tool_call(outcome="error", error_class="ToolException", ...)
  -> otherwise observe_tool_call(outcome="success", result_chars=len(text), ...)

on_tool_error(error, run_id)
  -> pops run_id from _start_times
  -> observe_tool_call(outcome=classify_tool_error(error), ...)
```

**LLM lifecycle:**

```
on_llm_end(response, run_id)
  -> LLM_CALLS_TOTAL.labels(status="success").inc()
  -> extracts token_usage from response.llm_output (if present)
  -> LLM_TOKEN_USAGE.labels(type="prompt").inc(prompt_tokens)
  -> LLM_TOKEN_USAGE.labels(type="completion").inc(completion_tokens)
  -> looks up model pricing (falls back to gpt-4o rates for unknown models)
  -> LLM_ESTIMATED_COST.inc(calculated_cost)

on_llm_error(error, run_id)
  -> LLM_CALLS_TOTAL.labels(status="error").inc()
```

#### Error resilience

Every callback method is wrapped in `try/except`. Metrics collection must never crash a request — if a callback fails
(e.g., unexpected `llm_output` format, missing `token_usage` key), it logs at DEBUG level and continues. This is critical
because `llm_output` format varies across LLM providers and can change between library versions.

#### Cost estimation

The handler matches `model_name` from `llm_output` against a prefix-based pricing table:

| Model prefix      | Prompt (per 1M tokens) | Completion (per 1M tokens) |
| ----------------- | ---------------------- | -------------------------- |
| `gpt-4o-mini`     | $0.15                  | $0.60                      |
| `gpt-4o`          | $2.50                  | $10.00                     |
| `gpt-4-turbo`     | $10.00                 | $30.00                     |
| `claude-sonnet-4` | $3.00                  | $15.00                     |
| `claude-opus-4`   | $15.00                 | $75.00                     |
| `claude-haiku-4`  | $0.80                  | $4.00                      |

Unknown models fall back to `gpt-4o` pricing (the conservative default). Claude pricing is informational — when using an
Anthropic Max subscription (direct API via `claude setup-token` or via `claude-max-api-proxy`), the actual cost is the
flat subscription rate. The total cost counter is monotonically increasing — Prometheus `rate()` computes cost per time
window for the dashboard.

### Exposition

`GET /metrics` returns all metrics in Prometheus exposition format via `prometheus_client.generate_latest()`.

### Health gauge updates

`GET /health` updates the `sre_assistant_component_healthy` gauge for each component after checking its status. This
means the gauge reflects the last health check result. Prometheus scrapes `/metrics` on its own schedule, so the gauge
value between health checks remains at the last-known state.

## Report Generation Flow

The weekly report is generated via direct API queries (not the LangChain agent) for determinism and cost efficiency.
One LLM call writes the "Needs you" list; everything else is rendered from the data.

### On-demand (`POST /report`)

```
POST /report {lookback_days: 7}
  -> generate_report(lookback_days)
       -> collect_report_data(lookback_days)
            -> asyncio.gather(
                 _collect_alert_summary(),   # Grafana API
                 _collect_slo_status(),      # Prometheus (per-component availability; NaN read as None)
                 _collect_claude_cost(),     # Prometheus: gateway cost by app + the agent's own
                 _collect_loki_errors(),     # Loki: current + previous period, then samples and one hourly
                                             #   range query (timelines of the top 5 + new sources; render rates them)
                 _collect_backup_health(),   # PBS API (if configured)
                 traffic.collect_traffic(),  # Loki: seven instant queries in turn (this week, per IP, last week,
               )                             #   referrers); home split + offline countries → TrafficData, or None
       -> ReportData(...)                       # collected data, needs_you empty
       -> _load_previous_report()               # Memory store (if configured)
       -> _generate_needs_you(report_data, prev)
            -> _generate_narrative()            # One LLM call on _needs_you_input() (no retry for on-demand)
            -> parse_needs_you(answer)          # JSON array → ≤ 3 NeedsYouItem, or None
            -> rule_based_needs_you()           # when None: fixed rules, source "rules"
       -> render.build_view(report_data, timezone, cost_warn_usd, traffic=report_data["traffic"])
       -> render.render_text(view)              # plain text
       -> render.render_html(view)              # HTML email, inline styles
       -> _archive_report(report_data, text)    # Memory store (if configured)
       -> _compute_post_report_baselines(days)  # Prometheus → Memory (if configured)
       -> return GeneratedReport(markdown=text, html, subject)
  -> send_report_email(result.markdown, result.html)  (if SMTP configured)
       # Sends multipart/alternative: HTML + plain-text fallback
  -> REPORTS_TOTAL.labels(trigger="manual", status="success").inc()
  -> REPORT_DURATION.observe(elapsed)
  -> return ReportResponse(report=result.markdown, emailed=bool, timestamp=iso)
```

`POST /report` does not pass `result.subject` yet, so an email it sends carries the generic subject.

### Scheduled (APScheduler)

```
start_scheduler()  (called in FastAPI lifespan)
  -> CronTrigger.from_crontab(settings.report_schedule_cron, timezone=settings.user_timezone)
       # weekday numbers count from Monday = 0: "0 20 * * 1" fires on Tuesday
  -> AsyncIOScheduler.add_job(_scheduled_report_job)
  -> _scheduled_report_job()  (fires on cron schedule)
       -> generate_report(max_narrative_retry_seconds=21600)
            -> _generate_narrative(..., max_retry_seconds=21600)
                 # Retries LLM call with exponential backoff (30s → 60s → ... → 1800s cap)
                 # on transient errors (429, 5xx, network) for up to 6 hours
       -> send_report_email(result.markdown, result.html, result.subject)  (if configured)
       -> REPORTS_TOTAL.labels(trigger="scheduled", status=...).inc()
```

### Preview (`make report-preview`)

```
scripts/run_report.py --preview DIR
  -> generate_report()                       # live data, needs .env; no retry
  -> write DIR/report-preview.html and DIR/report-preview.txt
  -> print the subject                       # nothing is emailed
```

### Narrative Retry (Exponential Backoff)

The `_generate_narrative()` function accepts a `max_retry_seconds` budget. When a transient LLM error occurs (HTTP 429
rate limit, 5xx server error, or network failure, including the SDKs' own connection and timeout errors), it retries with exponential backoff:

- **Initial delay:** 30 seconds
- **Backoff factor:** 2x per retry (30s → 60s → 120s → 240s → ...)
- **Max per-retry delay:** 1800 seconds (30 minutes)
- **Scheduled reports:** 6-hour budget — the report is delayed rather than sent with the rule-based list
- **On-demand (`POST /report`):** No retry (budget = 0) — fails immediately to avoid blocking the HTTP request

Non-retryable errors (401 auth, 400 bad request, etc.) fail immediately regardless of the budget. When the call fails
for good, `_generate_narrative()` returns a string starting `Narrative unavailable`, `parse_needs_you()` reads it as no
answer, and the rules write the list; the email says so.

### Collector Error Handling

Each collector runs independently. If a collector raises (e.g., Prometheus is down),
`asyncio.gather(return_exceptions=True)` catches it and stores `None` for that section. The report is always produced:
the section reads "No data" and its status-board row is grey. `_collect_claude_cost()` runs its two queries
separately: if only one fails, the other's apps are kept and the failed source is named in the email.

## Upgrade Advisor Flows

### Daily job

```
_scheduled_advisor_job()  (APScheduler, UPGRADE_ADVISOR_CRON; exceptions logged + runs_total{error})
  -> run_advisor()
       load_allowlist()                     # failure -> abort email, error run
       verify.verify_pending()              # skipped on dry run; also run once at app startup
       for each container (a failure is an error item; the loop continues):
         wud.get_container()                # no update / same digest -> nothing
         update_kind != "digest"            -> hold
         store.first_seen()                 # starts the min-age clock (also on dry run)
         releases.release_for_digest() x2, releases_between(), regression_issues()
         review.gate()                      # unreleased build / too new -> hold
         store.verdict_for()                # same digests, model review < 7 days old, still newest -> reuse it
         review.review()                    # code rules, else model; fails closed to needs_you
         store.refresh_verdict() | store.save_verdict()  # same verdict as the stale one: in place; not on dry run
       drop declined candidates (store.declined)
       plan_email(summary, today in USER_TIMEZONE, already-emailed containers) -> digest | urgent | none
       digest: batch every undecided item; urgent: only the new security items (store.clone_verdict if batched)
       store.create_batch(ids, UPGRADE_ADVISOR_BATCH_TTL_HOURS) -> approve URL .../batches/{id}#token=...
       store.deploys_since(last sent email, else 7 days)
       # a failure after the loop (store, plan, batch, deploys_since) -> abort email, error run
       email.render() -> send_report_email  # only when the plan is not "none"; not sent -> error run ("EmailNotSent")
       # render: one card per item to approve/decide, then couldn't review, deployed since the last email, waiting;
       # ends with advisor_sent_by() (also in render_abort and verify._send_failure_email)
       sent: store.mark_notified + record_email_sent; a digest not sent: store.set_digest_overdue
       runs_total{success}, last_success_timestamp, store.set_last_success()  # not on dry run
```

### Approve flow

```
every route: advisor configured? (404) -> Access JWT (generic 403) -> approvers listed? (403 "not configured")
             -> JWT email an approver? (403)
GET  /upgrades/batches/{id}        launcher page; its hash-pinned script moves #token=... into a form and POSTs it
POST /upgrades/batches/{id}/view   form token -> check_batch (no write) -> render (superseded items unticked)
POST /upgrades/batches/{id}        (Approve, action "../{id}")
  -> read bounded form -> check_batch -> parse ids -> validate_selection
  -> consume_batch (atomic, single use) -> record_decisions -> start_deploy (background task) -> "deploying N" page
background: deploy_approved()  # one at a time, under a lock
  per verdict: latest verdict? -> WUD candidate == reviewed digest? -> not already running?
               -> save "triggering" row (pre-deploy digest; write fails -> failed, never triggered)
               -> trigger_deploy (hard 600 s deadline)
               -> settle_trigger (+ settled_at): triggered | trigger_error | interrupted (shutdown)
               -> pending_verify -> _verify_later(delay)   # scheduled even if the settle write failed; it then skips the
                                                           #   still-"triggering" row and verify_pending reaps it later
               otherwise skipped / failed with the reason
```

### Verify flow

```
verify_pending()    # daily run and startup
  -> "triggering" rows started before now - (TRIGGER_TIMEOUT + REAP_GRACE) -> settle as interrupted, settled_at =
     started_at + TRIGGER_TIMEOUT (each row on its own)
  -> every pending_verify row whose settled_at (else started_at) is older than the delay -> verify_deploy
verify_deploy(id)   # after the delay, or from verify_pending()
  -> WUD running digest == approved?   (no -> digest_mismatch; trigger_state interrupted/trigger_error and still the
                                        pre-deploy digest -> failed "not deployed (...)", no restore advice)
  -> readiness URL 2xx?                (no -> failed)
  -> Loki error burst vs baseline?     (burst -> failed; Loki unavailable -> warning only)
  -> finish_deploy() compare-and-set   (loser discards: no second email or metric)
  -> deploys_total{outcome}; failed / mismatch -> email with latest PBS backup time
```

## Image Digest Flow

```
_scheduled_image_digest_job()  (APScheduler, IMAGE_DIGEST_CRON; exceptions logged + image_digest_runs_total{error})
  -> run_image_digest()                    # src/digests/job.py; dry run: python -m src.digests --dry-run
       INCIDENT_DB_PATH empty -> error run (a dry run decides without it)
       images.collect()
         grafana_alerts._grafana_get(RULES_PATH)   # failure -> error run, nothing sent
         parse_firing()                     # the 3 rules by uid (name fallback), Alerting instances only
         advised_containers()               # advisor allowlist; unreadable -> filter nothing, warn
       fingerprint(items)                   # sha256 of sorted identifying labels (no __*, no grafana_folder)
       store.get_state()                    # table image_digest_state in the incidents DB
       decide()                             # nothing firing / first / set changed / >= 7 days -> send, else skip
       message.compose()                    # <= 1024 chars, "+N more", source line last
       dry run -> return decision + push    # sends and records nothing
       skip    -> store.record_checked(), runs_total{skipped}, last_success_timestamp
       send    -> incidents.pushover.send()  # not ok -> error run, nothing recorded (tried again next run)
               -> store.record_sent(), runs_total{sent}, last_success_timestamp
```

## Health Check Flow

`GET /health` checks each dependency:

1. Prometheus — `GET /-/healthy`
2. Grafana — `GET /api/health` with auth header
3. Loki (if configured) — `GET /ready`
4. TrueNAS (if configured) — `truenas_ping()` (`src/agent/tools/truenas_rpc.py`): JSON-RPC over `wss://` with
   `auth.login_ex`, then `core.ping`, all within one 5 s limit. A `TRUENAS_URL` that is not https/wss is unhealthy
   without a connection, so the key is never sent in clear.
5. Proxmox VE (if configured) — `GET /api2/json/version` with API token
6. PBS (if configured) — `GET /api2/json/version` with API token
7. OAuth token (`LLM_PROVIDER=anthropic` only) — `oauth_refresh.get_token_health()`
8. Vector store — `index_state()` (`src/agent/retrieval/index.py`): unhealthy when the store is missing or its live
   collection is empty; an index out of date with the runbooks is healthy with a detail line
9. MCP server — healthy only when the lifespan set the server and the dispatch target, and `list_tools()` returns
   exactly the count the registry enables (above zero)

Each result sets `sre_assistant_component_healthy{component}`. Returns overall status: "healthy" (all OK), "degraded"
(some failing), "unhealthy" (all failing). The HTTP status is 200 in every case.

## Eval Framework Flow

The eval framework (`make eval`) tests the agent's end-to-end reasoning with real LLM calls against mocked
infrastructure. It runs separately from `make test` because it costs tokens.

```
scripts/run_eval.py
  -> load_eval_cases(case_ids)           # YAML files from src/eval/cases/
  -> check_judge(provider)               # anthropic: one short judge call through the CLI; on a refused
                                         # login, print how to sign in and exit(2) before any case runs
  -> for each case:
       run_eval_case(case, api_key, model, ...)
         1. Build fake Settings (Settings.model_construct: real LLM key, fake infra URLs, no .env)
         2. Patch src.config._load_settings, so every get_settings() call returns them
         3. Disable runbook_search (no vector store needed)
         4. respx mocks from case.mocks; FakeTruenas answers case.truenas (JSON-RPC over wss, unseen by respx)
         5. build_agent(), then ask on its path: LangGraph graph.ainvoke() (openai)
            or the SDK's query() (anthropic; its tool server runs in-process, so the mocks answer)
         6. Tool names from AIMessage.tool_calls (LangGraph) or ToolUseBlocks (SDK)
         7. Score tools: missing = must_call - called, forbidden = must_not_call ∩ called
         8. Judge answer: send (question, answer, rubric) to the grading model:
            ChatOpenAI (openai) or the SDK's query() with no tools (anthropic)
         9. Return EvalResult(tool_score, judge_score, answer)
       print_case_result(result)
  -> print_summary(results)
  -> exit(0 if all passed else 1)
```

### Why not `invoke_agent()`?

`invoke_agent()` discards the message list and returns only the final text. The eval runner needs the messages to
score tool choice deterministically, so it calls each path itself (`_ask_langgraph`, `_ask_sdk` in
`src/eval/runner.py`) and repeats the short answer extraction. It also skips the history and memory side effects.

### Why HTTP-level mocking (not tool-function mocking)?

HTTP-level mocking via respx tests the full tool implementation — URL construction, headers, query parameters, response
parsing, error formatting. Function-level mocking would only test whether the LLM picks the right tool name. TrueNAS
speaks JSON-RPC over a websocket, so for the same reason it is faked at the transport (`FakeTruenas`), not per tool.

### Eval cost estimation

Each eval case makes **multiple real LLM API calls** — the agent runs a ReAct loop (2–4 round-trips per case), and then
the judge makes one additional call. Every round-trip resends the full accumulated context, so the dominant cost driver
is the **system prompt (~6,400 tokens) and tool definitions (~1,500+ tokens)** included in every call.

**Token breakdown per eval case (gpt-4o-mini):**

| Component | Prompt tokens | Completion tokens |
| --------- | ------------- | ----------------- |
| Agent round 1 (decide tool) | ~7,930 (system + tools + question) | ~50 (tool call) |
| Agent round 2 (answer or next tool) | ~8,180 (+ prev completion + tool result) | ~200 (answer) |
| Additional rounds (multi-tool cases) | +200 per round | ~50-200 per round |
| Judge call | ~500 (question + answer + rubric) | ~50 (JSON verdict) |

**Cost per case (gpt-4o-mini at $0.15/$0.60 per 1M prompt/completion):**

| Case type | Prompt tokens | Completion tokens | Cost |
| --------- | ------------- | ----------------- | ---- |
| Simple (1 tool, 2 LLM calls) | ~16,600 | ~300 | ~$0.003 |
| Complex (3 tools, 4 LLM calls) | ~33,000 | ~450 | ~$0.005 |

**Full suite (33 cases, mixed complexity): ~$0.10–0.17 per run.**

Key factors that make eval expensive relative to naive token estimates:
- System prompt (25KB / ~6,400 tokens) is resent on **every** LLM round-trip
- Tool schemas (~300 tokens each × 5–9 tools) are resent on every round-trip
- Multi-tool cases compound: each round adds all prior messages to the context
- The judge call is cheap (~$0.0001) but there are 32 of them
