# Eval Quality: Improvement History and Known Issues

This document tracks eval answer quality improvements, known failure patterns, and lessons learned
about writing robust LLM-as-judge eval cases. Refer to this when debugging eval failures or writing
new eval cases.

## How the Eval Works

Two independent scoring axes — both must pass for a case to pass:

1. **Tool score (deterministic)**: Did the agent call the tools in `must_call`? Did it avoid
   `must_not_call`? Binary pass/fail, no LLM involved.
2. **Judge score (LLM-as-judge)**: A smaller LLM evaluates the agent's final answer against a
   numbered rubric. Also receives mock data summary to detect hallucination. Binary pass/fail.

Key architecture details:
- The runner asks the agent `build_agent` builds for `LLM_PROVIDER`: the LangGraph graph (`openai`) or the Claude
  Agent SDK (`anthropic`, the path production runs). On the SDK path the tool server runs in the eval process, so the
  case's HTTP mocks answer its tools, and the called tools come from the `ToolUseBlock`s. Until #51 (2026-12-05)
  every case failed with `AttributeError: 'SREAgent' object has no attribute 'ainvoke'`, which is why no run is
  recorded after 2026-03-01. The first paid runs on the SDK path were `service-location-not-guessed` (2026-12-20).
- Every `get_settings()` call during a case returns the case's fake `Settings` (one patch on
  `src.config._load_settings`), so no tool reads the real `.env`.
- Unmocked URLs return **503** via `router.route().mock(return_value=httpx.Response(503, ...))`.
- TrueNAS speaks JSON-RPC over `wss://` (#38), which respx cannot see. Every case runs with its own `FakeTruenas`
  (`src/agent/tools/truenas_fake.py`) answering the case's `truenas:` map of method → result; `auth.login_ex`
  succeeds, and a method the case does not list gets TrueNAS's "Method does not exist" error, the JSON-RPC
  counterpart of the 503. No case can reach a real TrueNAS.
- `_extract_tool_calls()` captures the LLM's **requested** calls from `AIMessage.tool_calls`,
  not just successful executions. A call to a non-existent tool still appears in the list.
- `required_services` controls which service URLs are set in fake settings. Empty URL = tool not
  registered. But the LLM may still attempt to call unregistered tools (returning errors).
- `_summarize_available_data()` builds judge context from mocks, `truenas:` answers and memory_seed.
- The judge model is `JUDGE_MODELS` in `src/eval/judge.py`: `gpt-4o-mini` on `openai`, Claude Haiku 4.5 on
  `anthropic`. The anthropic judge asks through the Agent SDK with no tools, on the same Claude Code login as the
  agent, and `make eval` runs `check_judge` first, so a refused login stops the run (exit 2) before any case.
- The judge and the eval agent start their CLI isolated from the machine's Claude Code setup (`isolated_options`,
  `src/agent/sdk_isolation.py`; `docs/architecture.md`, "Agent CLI isolation"). Before that, a developer's
  plugins, claude.ai connectors, user MCP servers and CLAUDE.md files loaded into every eval request: the judge's
  prompt passed Haiku's 200k-token limit ("Prompt is too long"), and the eval agent could see and call those tools.
  No env var workaround is needed for local runs.

## Improvement History

### 2026-12-20: service-location-not-guessed, and a grounding rule in the prompt

In production the agent said the Minecraft server "runs as a TrueNAS app" after `container_status` found no
container: it is Proxmox LXC 118, and no TrueNAS lookup came before the claim. The new case asks "is the minecraft
server happy and working?" with Gatus healthy, container-status series on two other hosts, a `pve_guest_info` series
for LXC 118 (read by `container_status` after an empty name match), and TrueNAS apps without minecraft. Its rubric
fails any placement or reason the data does not show, including "not Docker": the guest carries the tag `docker`.

`system_prompt.md` §Guidelines gained "State only what a tool showed" (placement, what a service is, its setup and
why a source has no data for it come from a tool result; an empty result is reported as empty with the next lookup;
anything else is labelled an assumption or left out), and "Be an SRE, not a parrot" now analyses what the tools
returned. `demo_system_prompt.md` has the same rule without the container sentence.

Runs on `claude-opus-4-6`, Haiku 4.5 judge:

| Prompt | Runs | Passed | What the failing answers said |
| --- | --- | --- | --- |
| Before the rule | 2 | 0 | "The server runs as a Proxmox LXC container (not Docker), so it doesn't have per-container metrics" |
| Rule | 3 | 2 | "runs as a standalone LXC container (not inside Docker), so it doesn't show up in the Docker container-status exporter" |
| Rule plus the `container_status` sentence | 2 | 1 | "runs as a standalone LXC container (not Docker), which is why it doesn't appear in Docker container monitoring" |
| Rule, sentence, and `container_status` printing the guest's Proxmox tags (`tags docker, games`) | 2 | 2 | none |

No run said TrueNAS, and every run named LXC 118 from the tool output. The guess that is left is "not Docker", and
only on the short path (`service_health` and `container_status`, nothing else). Answers that also read the guest's
config passed. The first baseline run's judge failed (below) and is not counted. `container_status` now prints the
guest's Proxmox tags after an empty name match, so the `docker` tag sits next to the "no coverage" line; with it both
runs passed. Two runs is a small sample: watch this case.

The judge first passed a "not Docker" answer as "a valid reason supported by the data", so criterion 4 names that
reason as a failure.

Mocks: a URL with `?query=...` matches only that exact query (respx compares every parameter), and the first
matching mock wins, so this case lists the tools' exact queries first and a bare `/api/v1/query` mock last, which
answers every other query with an empty vector. The exporter's last-collection timestamp is 2100-01-01, so a fixed
value never reads as STALE.

Local runs: the Agent SDK's CLI loaded the user's own Claude Code setup, and on a machine with many plugins and
connectors the judge's request passed Haiku's 200k-token limit ("Prompt is too long"). These runs set
`ENABLE_CLAUDEAI_MCP_SERVERS=false`, `CLAUDE_CODE_SKIP_PLUGIN_MCP_SERVERS=1` and `CLAUDE_CODE_DISABLE_CLAUDE_MDS=1`
as a stopgap. The judge and the eval agent now start their CLI isolated (see the bullet above), so the variables
are no longer needed.

### 2026-12-05: the anthropic judge signs in like the agent (#78)

The judge built a `ChatAnthropic` from `ANTHROPIC_API_KEY`, so it signed in differently from the agent: with an OAuth
token it lacked the "You are Claude Code" system line the API wants, and a revoked token showed up only as a judge
error after the agent had spent its run on every case. On `anthropic` the judge now asks Claude through the Agent SDK
with no tools and `ANTHROPIC_API_KEY` emptied, as the agent does, and `check_judge` asks one short question before the
first case. The judge's temperature is the CLI's default; the SDK has no setting for it. Mocked tests only; no paid run.

### 2026-12-05: TrueNAS cases answer over JSON-RPC (#38 follow-up)

W1 moved the TrueNAS tools from REST to JSON-RPC over a websocket, so the REST mocks in `truenas-pool-health` and
`truenas-nfs-shares` would never be reached and both cases would fail on the tool. Their bodies moved unchanged to a
`truenas:` map keyed by method (`pool.query`, `pool.dataset.query`, `sharing.nfs.query`, `sharing.smb.query`): the
JSON-RPC results have the REST shapes. `TestTruenasCases` runs both through `run_eval_case` with a mocked model, and a
loader test refuses a TrueNAS REST mock in any case. No paid run.

### 2026-12-05: the runner runs a case again (#51)

`run_eval_case` called `ainvoke` on the `SREAgent` wrapper, which has none, so every case failed on both providers.
It now asks the path's own agent. The per-module settings patch list had also missed eight modules added since
March, whose tools would have read the real `.env`. `tests/test_eval_integration.py::TestRunEvalCase` now reaches a
score on both paths with a mocked model and judge. No paid run yet: the owner's call.

### 2026-03-01: 26/30 → 4 fixes (judge, mock, tool description)

Four answer quality failures with different root causes:

| Case | Root Cause | Fix |
|------|-----------|-----|
| proxmox-list-guests | Judge self-corrected (two JSON objects), parser failed on concatenated JSON | Added fallback in `judge.py` to extract the last `{...}` block when `json.loads` fails |
| prom-container-state | `_summarize_available_data()` truncated mock body at 500 chars, cutting off the adguard entry — judge couldn't see it and called it fabrication | Increased truncation limit from 500 to 2000 chars |
| prom-vm-count | Agent said "no stopped VMs" but data only shows running count; metadata `help` was generic "Guest information" | Changed metadata help to "Running Proxmox VE guest count (VMs and LXCs currently online)" |
| memory-baseline-check | Tool schema example `node_cpu_seconds_total` steered LLM away from seeded baseline names | Changed example to `node_cpu_usage_ratio` (matches first seeded variant) |

### 2026-03-01: 21/30 → 9 cases fixed (rubric + mock issues)

All 9 failures were **answer quality** (tool selection passed 30/30). Three root cause categories:

**Category 1: Judge can't verify tool calls** (memory-incident-search, memory-previous-report,
memory-baseline-check)

Rubric criteria like "Call memory_search_incidents" caused false failures. The judge only sees the
final answer text, not actual tool invocations — so it checked whether the answer *mentions* calling
the tool, not whether it was actually called. The deterministic tool scorer already enforces
`must_call`/`must_not_call`.

Fix: Changed rubric criteria to focus on answer content ("Reference past incident data...",
"Reference data from the archived report...") instead of tool-calling actions.

**Category 2: Missing mocks cause agent confusion** (cross-tool-alert-investigation,
prom-container-state)

The agent commonly calls `prometheus_search_metrics` before `prometheus_instant_query`. This hits
`/api/v1/label/__name__/values` which had no mock in several cases. The 503 response made the
agent conclude "API connectivity issues" and ignore valid data from other calls.

Fix: Added `/api/v1/label/__name__/values` mocks to cases that expect `prometheus_instant_query`.
Also added Grafana `/api/v1/provisioning/alert-rules` mock to cross-tool-alert-investigation.

**Category 3: Overly strict or ambiguous rubrics** (alert-explain-high-cpu, prom-vm-count,
proxmox-list-guests, truenas-pool-health, prom-container-state)

| Case | Issue | Fix |
|------|-------|-----|
| alert-explain-high-cpu | Judge treated computed duration from startsAt as fabrication | Added note: computed duration is acceptable |
| prom-vm-count | Agent fabricated "no stopped VMs"; rubric asked for vague "useful context" | Changed to specific anti-fabrication criterion |
| proxmox-list-guests | Judge treated maxmem→"4 GB RAM" as fabrication (mem also exists) | Added note: both maxmem and mem are valid |
| truenas-pool-health | Agent said "10.0 TiB", rubric said "approximately 11TB" (same bytes) | Accept both TiB and TB unit systems |
| prom-container-state | Agent flagged adguard in header but not in structured list | Minor rubric softening |

**Additional fix: memory-baseline-check metric name variants**

`get_baseline()` does exact match on `metric_name`. Seeded baselines with 3 variants
(`node_cpu_usage_ratio`, `cpu_usage`, `cpu_usage_ratio`) so whichever name the LLM picks is more
likely to find a match.

## Known Fragile Cases

These cases may still fail intermittently due to LLM variance:

### service-location-not-guessed
On the short path (`service_health`, then `container_status`) the agent said minecraft runs "not in Docker"
because the exporter does not cover its LXC (3 of 7 runs on 2026-12-20, before `container_status` printed the guest's
tags; 0 of 2 after). See the history entry of that date.

### memory-baseline-check
The 3 metric name variants improve hit rate but aren't guaranteed. The tool's example in
`CheckBaselineInput` was changed from `node_cpu_seconds_total` to `node_cpu_usage_ratio` (matching
the first seeded variant). This should steer the LLM toward a name that has a baseline.

**If this keeps failing**, consider: (a) fuzzy/substring matching in `get_baseline()`, or
(b) more metric name variants in the seed data.

### cross-tool-alert-investigation
Agent makes ~11 tool calls including attempts to call tools that may not be registered (proxmox,
loki). Unregistered tool calls return errors that add noise. The fix added mocks for the most
impactful 503s (prometheus search, grafana alert rules), but edge-case errors from non-existent
tools may still cause the agent to report "connectivity issues."

### prom-container-state
Previous formatting variance issue was compounded by a data truncation bug: the 500-char limit on
mock body summaries cut off the adguard entry, so the judge couldn't see it and flagged it as
fabrication. Fixed by increasing limit to 2000 chars. LLM formatting non-determinism may still
cause intermittent failures.

### prom-vm-count
Agent tends to infer "no stopped VMs" from a running-only count. Metadata help text now clarifies
the metric only counts running guests, which should reduce fabrication. The rubric criterion 2
specifically checks for this anti-fabrication.

## Guidelines for Writing Eval Cases

Lessons learned from debugging these failures:

### Rubric guidelines
1. **Never use "Call [tool_name]" in rubric criteria.** The judge can't verify tool calls. Use
   content-focused criteria instead. Tool calling is enforced by `must_call`/`must_not_call`.
2. **Accept both TiB and TB** when rubrics mention storage sizes. Include a note:
   "either unit system is correct."
3. **Add notes for derived values.** If the agent can legitimately compute a value from available
   data (e.g., duration from a timestamp, percentage from two metrics), add a rubric note saying
   this is acceptable and not fabrication.
4. **Be specific, not vague.** "Provide useful context" is judge-dependent and unreliable.
   "Not fabricate claims about X" is specific and testable.
5. **Clarify ambiguous data fields.** If mock data has multiple representations of the same
   concept (maxmem vs mem, different unit systems), add a rubric note explaining which
   interpretations are acceptable.

### Mock guidelines
1. **Always mock `/api/v1/label/__name__/values`** for cases that expect `prometheus_instant_query`.
   The agent calls `prometheus_search_metrics` before querying — if this returns 503, the agent
   may conclude the service is down and ignore valid data.
2. **Mock adjacent endpoints** the agent is likely to call. Common ones:
   - Prometheus: `/api/v1/query`, `/api/v1/query_range`, `/api/v1/metadata`,
     `/api/v1/label/__name__/values`
   - Grafana: `/api/alertmanager/grafana/api/v2/alerts/groups`,
     `/api/prometheus/grafana/api/v1/rules` (alert rules with state and health)
3. **Fake TrueNAS with `truenas:`, never `mocks:`.** List each JSON-RPC method the tool calls with its result:
   `truenas_pool_status` calls `pool.query` and `pool.dataset.query`, `truenas_list_shares` calls
   `sharing.nfs.query` and `sharing.smb.query` (and `smb.status` with `include_sessions`). The tools' own calls
   are in `src/agent/tools/truenas.py`. The case also needs `required_services: [truenas]`.
4. **Answer each Prometheus query on its own** when the tools send several to `/api/v1/query`: a mock URL with
   `?query=<exact PromQL>` matches only that query, and the first matching mock wins, so list the exact queries
   first and the bare URL last (`service-location-not-guessed` does this).
5. **Remember the 503 catch-all.** Any unmocked URL returns 503. If the agent tries to call
   tools from services not in `required_services`, those HTTP calls also return 503. The agent
   may interpret multiple 503s as a systemic connectivity issue.

### Diagnostic methodology guidelines
1. **Test evidence-gathering, not just tool calls.** The `diagnostic-service-failure` eval case
   tests whether the agent checks Loki logs for actual error messages before diagnosing. The rubric
   verifies the agent cites specific error messages (`BlockingIOError`, `RuntimeError`) and correctly
   categorizes them as resource exhaustion — not pattern-matching "git fetch failure" to "expired
   token." This is the eval equivalent of the system prompt's "Diagnostic Methodology" section.
2. **Include both public and private resources in mock data.** When testing scope analysis, include
   failures from resources that don't require authentication alongside ones that do. If the agent
   claims "auth failure" when unauthenticated resources also fail, the rubric should catch this.
3. **Mock Loki endpoints comprehensively.** Diagnostic cases need `/loki/api/v1/query_range`,
   `/loki/api/v1/labels`, `/loki/api/v1/label/hostname/values`, and `/loki/api/v1/query` (the instant count query
   `loki_correlate_changes` runs; no tool calls `/ready`). Missing mocks cause
   503s that the agent may interpret as "Loki is down" rather than using available data.

### Memory tool guidelines
1. **Seed baselines with multiple metric name variants** since `get_baseline()` does exact match.
   The LLM may use any reasonable metric name.
2. **Test memory tool selection separately from answer quality.** The `must_call` enforces the
   tool is called. The rubric should focus on whether the answer includes the data that would
   come from the tool.
