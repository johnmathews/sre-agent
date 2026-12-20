# Tool Reference

One section per tool the SRE assistant serves. Each tool is listed once in `TOOL_SPECS` in
`src/agent/tool_registry.py`, and that registry builds all three tool surfaces: `/mcp`, the SDK agent's in-process
`sre` server and the LangGraph agent's tools.

The MCP server at `/mcp` exposes up to 37 tools. Each tool group registers only when its configuration is set, so a
deployment usually shows fewer. The chat agent gets the same tools minus the two conversation history tools, so up to
35. The counts come from the registry:

```bash
uv run python -c "from src.agent.tool_registry import TOOL_SPECS as t; print(len(t), 'tools;', sum('agent' in s.surfaces for s in t), 'on the agent')"
# 37 tools; 35 on the agent
```

`tests/test_docs_tool_reference.py` fails when a tool in the registry has no `### <name>` section here, when a section
names a tool the registry does not have, or when the count above is wrong. To connect a client, get a service token
and see which tools a deployment serves, read [mcp-clients.md](mcp-clients.md).

## Server Instructions and Descriptions

Guidance that applies to every tool is sent once, as the MCP `instructions` string in the `initialize` result (`SERVER_INSTRUCTIONS` in `src/api/mcp_server.py`). It states what the server covers, that every tool is read-only except `memory_record_incident`, that clients call `get_current_time` before building a time range, and the accepted time forms (`now`, `now-1h`, `-1h`, `1h`, RFC3339, Unix seconds). Tool descriptions hold only facts about their own tool and never repeat a shared preamble. The SDK agent does not receive these instructions: its system prompt (`src/agent/system_prompt.md`) already tells it to use `get_current_time`, and each time argument documents its accepted forms.

## Conditional Registration

Each `ToolSpec` carries the setting that enables it. A group whose setting is empty is not registered, makes no
connection and logs one INFO line at startup naming its tools and the missing setting (for example
`loki tools disabled on mcp: loki_query_logs, ... (LOKI_URL not set)`).

| Tool Group       | Tools                                                                                                      | Required Config             | Always Available          |
| ---------------- | ---------------------------------------------------------------------------------------------------------- | --------------------------- | ------------------------- |
| Time             | `get_current_time`                                                                                         | None                        | Yes                       |
| Prometheus       | `prometheus_search_metrics`, `prometheus_instant_query`, `prometheus_range_query`, `scrape_targets`, `container_status` | `PROMETHEUS_URL`            | Yes (required)            |
| Grafana Alerting | `grafana_get_alerts`, `grafana_get_alert_rules`                                                            | `GRAFANA_URL`               | Yes (required)            |
| Grafana Dashboards | `grafana_get_dashboard`, `grafana_search_dashboards`                                                     | `GRAFANA_URL`               | Yes (required)            |
| Upgrade Status   | `upgrade_status`                                                                                           | `PROMETHEUS_URL`; `UPGRADE_ADVISOR_DB_PATH` adds verdicts and deploys | Yes |
| Service Health   | `service_health`                                                                                           | `PROMETHEUS_URL`, `GRAFANA_URL`; `LOKI_URL` adds the error count | Yes |
| RAG              | `runbook_search`                                                                                           | None (reads the Chroma store the server builds and keeps current) | Yes (a store not yet built returns an error) |
| Loki             | `loki_query_logs`, `loki_metric_query`, `loki_list_label_values`, `loki_correlate_changes`                 | `LOKI_URL`                  | No                        |
| Proxmox VE       | `proxmox_list_guests`, `proxmox_get_guest_config`, `proxmox_node_status`, `proxmox_list_tasks`             | `PROXMOX_URL`               | No                        |
| TrueNAS SCALE    | `truenas_pool_status`, `truenas_list_shares`, `truenas_snapshots`, `truenas_system_status`, `truenas_apps` | `TRUENAS_URL`               | No                        |
| HDD Power Status | `hdd_power_status`                                                                                         | `TRUENAS_URL` and `PROMETHEUS_URL` | No                 |
| PBS              | `pbs_datastore_status`, `pbs_list_backups`, `pbs_list_tasks`                                               | `PBS_URL`                   | No                        |
| Memory           | `memory_search_incidents`, `memory_record_incident`, `memory_get_previous_report`, `memory_check_baseline` | `MEMORY_DB_PATH`            | No (on in production since 2026-12-05) |
| Change Timeline  | `what_changed`                                                                                             | Any of `UPGRADE_ADVISOR_DB_PATH`, `PROXMOX_URL`, `LOKI_URL`; each adds its source | No |
| Conversation History | `sre_agent_list_conversations`, `sre_agent_get_conversation`                                           | `CONVERSATION_HISTORY_DIR`  | No (`/mcp` only)          |

`/health` follows the same rule: it checks only the configured services.

With `DOCUMENTATION_MCP_URL` set, the SDK agent also connects to an external documentation MCP server and may call its
tools (`mcp__docs__*`, such as `search_docs`). Those tools belong to that server. They are not in the registry and
`/mcp` does not serve them. With `DOCUMENTATION_MCP_TOKEN` also set, every request to
that server carries `Authorization: Bearer <token>`, which the server uses to name the agent as a trusted caller;
without it the agent is anonymous there. The public demo never gets the documentation MCP or its token.

## MCP Server Endpoint

`/mcp` serves every enabled tool over Streamable HTTP, so MCP clients call tools directly without the agent loop.
Cloudflare Access guards the public hostname. The app also checks the Access JWT itself (`McpAccessCheck`), because
the container port is reachable on the LAN. `MCP_ACCESS_MODE` sets what the check does: `off`, `log` (the default:
name callers, refuse none) or `enforce` (403 without a valid JWT). Production runs `enforce` (since 2026-12-05), so a
request without a valid Access JWT gets 403. The modes, the client names and the
rollout are in [architecture.md](architecture.md#access-check) and [mcp-clients.md](mcp-clients.md).

**How a tool reaches `/mcp`:** `src/api/mcp_server.py` adds one MCP tool per spec that the settings enable:

- Name and description are the LangChain tool's own. The input schema is its Pydantic `args_schema`, so every
  parameter carries its description and its limits (`minimum`, `maximum`, `minLength`, `pattern`, ...).
- No output schema: results are plain text.
- Annotations: `readOnlyHint: true` on every tool except `memory_record_incident` (`readOnlyHint: false`,
  `destructiveHint: false`, `idempotentHint: false`). `openWorldHint: false` on the tools that read only local state
  (`get_current_time`, `runbook_search`, the memory and conversation tools).
- Every call is validated against the schema before the tool runs. Invalid arguments get an `isError` result that
  names each field, e.g. `Invalid arguments for loki_query_logs: limit: Input should be less than or equal to 1000`.
- Argument names the schema does not declare are refused too (each schema says `additionalProperties: false`), and
  the error lists the accepted names, so a guessed name such as `since` never silently falls back to defaults.
  A tool's own failure (`ToolException`) gets an `isError` result with its message.
- Each call writes one `tool_call` log line and the tool metrics (see
  [architecture.md](architecture.md#tool-call-log-line)).

**To add a tool:** follow [code-flow.md](code-flow.md#adding-a-tool). One of its steps adds the tool's section to this
page.

**Access patterns:**
- **`POST /ask`**: question, then the agent selects tools, then a synthesized answer (the webapp and CLI use it)
- **`/mcp`**: the client calls tools directly (lower latency, composable with other MCP servers, no agent overhead)

**Claude Code setup** (the full guide, with the `.mcp.json` variant, is [mcp-clients.md](mcp-clients.md)):
```bash
claude mcp add --transport http \
  --header "CF-Access-Client-Id: <id>" \
  --header "CF-Access-Client-Secret: <secret>" \
  -- sre-agent https://<sre-mcp-host>/mcp
```

## Time (always enabled)

### get_current_time

Return the current date, time, weekday, and the user's local time. Used by the agent to ground "how long ago" claims and to verify the day-of-week for past events instead of deriving it by mental modular arithmetic (a known LLM failure mode).

- **Input:** none
- **Returns:** UTC ISO timestamp, UTC epoch seconds, weekday name, today's date, the user's IANA timezone, and the user's local time
- **Example questions where the agent calls this:** "How long has truenas been up?", "When did this incident start, in local time?", "What day was the last backup?"
- **User timezone:** controlled by `USER_TIMEZONE` env var (default `UTC`). Used by both this tool and the system prompt's "Current Date and Time" section.

## Prometheus (always enabled)

### prometheus_search_metrics

Search for available Prometheus metric names matching a substring.

- **Input:** `search_term` (string)
- **Example questions:** "What MikroTik metrics are available?", "Find CPU-related metrics"
- **Returns:** Matching metric names with type and description from metadata

### scrape_targets

List Prometheus scrape targets and their health (`GET /api/v1/targets?state=active`).

- **Input:** `job` (optional; letters, digits and `_ : . -`, at most 100; matched against each target's `job` label,
  not its scrape pool, which relabelling can name differently), `only_down` (default `false`; list only targets whose health is `down`)
- **Example questions:** "Which scrape targets are down?", "Is the fastapi job being scraped?"
- **Returns:** A summary line (`N targets, M down across K jobs`), then one line per target with down targets first, then
  unknown, then up: job, instance, hostname, health, last scrape in UTC with its age, scrape duration and `lastError` cut
  to 200 characters. At most 100 targets are listed, with `showing N of M` when more match.
- **Errors:** An invalid `job`, an unreachable Prometheus, a timeout or an HTTP error raises a tool error.

### prometheus_instant_query

Query Prometheus for the current value of a metric (instant query).

- **Input:** `query` (PromQL string), `time` (optional; same forms as the range query's `start`, defaults to now)
- **Example questions:** "What is the current CPU usage on jellyfin?", "How many VMs are running?"
- **Returns:** Formatted metric values with labels. At most 50 series print, with "showing 50 of M series" above
  them. cadvisor's `container_label_*` labels (Compose metadata) are hidden unless the query names one, and one note
  says how many were hidden.
- **Safeguard:** If the query uses `max_over_time` and returns negative values (or wraps `max_over_time` in `abs()`), a
  warning is appended to the output explaining that `min_over_time` + `abs()` should be used instead for peak magnitude
  of negative metrics (e.g. download bytes/sec)
- **Container-status series:** `container_state`, `container_health` and the other container-status exporter metrics
  carry `hostname="infra"` (the exporter's host); the container's host is in `exported_hostname`. The description
  says so and points to `container_status`.
- **Baseline enrichment:** when the memory store is configured, stored baselines for the returned metrics are
  appended. A failure there logs a WARNING and the result returns without them.

### prometheus_range_query

Query Prometheus for metric values over a time range.

- **Input:**
  - `query` (PromQL).
  - `start` (default `1h`) and `end` (default `now`): `now`, a duration before now (`24h`, `-24h`, `now-24h`,
    compound `1h30m`), RFC3339, or Unix seconds. The tool resolves them and sends Unix seconds to Prometheus.
  - `step` (optional): a duration (`15s`, `5m`, `1h30m`) or seconds, at most `1d`. Omitted, the tool picks
    `max(15s, range/250)` rounded up to 15s, 1m, 5m, 15m, 1h, 6h or 1d, so a series has at most 250 points.
- **Limits:** the range may span up to 90 days (Prometheus retention). An explicit step must keep the range under
  11,000 points; the error names the smallest step that fits. Every validation error lists the accepted forms.
- **Example questions:** "How has CPU changed over the last hour?", "Show memory usage for the past day"
- **Returns:** Time series data with sample counts and per-series summary statistics (min, max, avg). Sample times
  print as `YYYY-MM-DD HH:MM:SSZ`. The series cap and `container_label_*` hiding match the instant query.

### container_status

Report Docker container state across hosts from the container-status exporter, with start times from cadvisor.

- **Input:**
  - `host` (optional, at most 64 characters: letters, digits, space and `. _ -`): matched through `host_key`, so
    `media`, `media vm` and `Media VM` name the same host.
  - `name` (optional, at most 128 characters, no control characters): a case-insensitive substring of the container
    name.
  - `only_problems` (default `false`): list only containers that are not running, are unhealthy, restarted in the
    last 24 hours or run an outdated image.
- **Data:** nine concurrent instant queries: `container_state`, `container_health`, `container_restart_count`,
  `increase(container_restart_count[86400s])`, `container_image_outdated` and `container_image_info` (all
  `job="container-status"`), cadvisor `container_start_time_seconds`, `up{job="container-status"}` and
  `portainer_exporter_last_scrape_timestamp`. The exporter's series carry `hostname="infra"` (the exporter's own host)
  and the container's host in `exported_hostname`, so the tool keys each container on
  `(host_key(exported_hostname), container_name)` and joins cadvisor's `(host_key(hostname), name)` to it. It filters
  in Python, never on the `hostname` label.
- **Example questions:** "Is jellyfin running?", "Which containers on media have problems?", "When did tubearchivist
  last start?"
- **Returns:** A summary line, the exporter's state (`up` and the last collection time with its age; flagged stale when
  `up` is 0 or missing, or the last collection is over 5 minutes old), then one line per container with problems first:
  `host/name: state[, health], restarts N (+M in 24h), started <UTC> (<age>), image <ref> (<version>)`, prefixed with
  `PROBLEM (reasons)` when it has any; an outdated image reads `(<current> -> <available> available)`. At most 150 containers print, with `showing 150 of M`. A source that fails prints
  `<source>: unavailable: <reason>` and the other sources still render. An unknown `host` lists the known hosts.
- **A name that matches no container:** only hosts with a running Portainer agent report, so a service can run outside
  the exporter's view (a Proxmox guest without an agent, for example). When `name` matches no container on
  any covered host, the tool runs one more instant query, `pve_guest_info{name=~"(?i).*<name>.*"}` (the name
  regex-escaped), and prints, under `No containers match name '<name>'.`:
  - for a matching guest: `Proxmox guest 'minecraft' (lxc 118 on node proxmox, running, tags docker, games) exists
    but is not among the hosts container_status reports (only hosts with a running Portainer agent report).` (type, id, node, status and
    the Proxmox tags come from the series' labels; several guests share one line, at most 10 print). A guest whose name is a covered host says
    so and names the `host=` filter that lists its containers.
  - for no matching guest: `No Proxmox guest name contains '<name>' either; try truenas_apps or
    proxmox_list_guests.`
  - if the lookup fails: `Proxmox guest lookup failed: <reason>`.

  Then `Covered hosts: <every host the exporter reports>.` With a `host` filter, a name that matches containers on
  other hosts prints `Name '<name>' matches containers on other hosts: <hosts>.` instead, with no extra query. A
  name that matches, an unknown host, or no exporter series at all also sends no extra query.
- **Errors:** If `container_state` itself fails, the tool raises an error that names every failed source.
- **For other tools:** `collect_containers(host=None, name=None, restart_window_seconds=86400)` in
  `src/agent/tools/containers.py` returns the same data as records (`ContainerReport`), never raises for an HTTP or
  response error, and lists failed sources in `unavailable`. `restart_window_seconds` sets the window of the restart
  delta (`restarts_in_window` on each record). `container_status` keeps 24h; `service_health` passes its own window.

## Grafana Alerting (always enabled)

### grafana_get_alerts

Fetch current alerts from Grafana's alerting system.

- **Input:** `state` (optional: "active", "suppressed", "unprocessed", or "firing" as an alias for "active"). Any
  other value is refused with the accepted list, on every call path.
- **Example questions:** "What alerts are firing?", "Are there any active alerts?"
- **Returns:** Alert name, severity, state, labels, annotations, start time. Labels starting with `__` (Grafana
  internals such as `__alert_rule_uid__`) are left out.
- **How it queries:** `GET /api/alertmanager/grafana/api/v2/alerts/groups` with no parameters, then filters by state
  in the tool. The endpoint's `filter` parameter takes label matchers, not states, so `filter=active` returned
  "HTTP 400 bad matcher format".
- **Incident history:** when the memory store is on, past incidents for the listed alert names are appended. A failed
  lookup logs a WARNING and the alerts still print.

### grafana_get_alert_rules

List Grafana alert rules with their current evaluation state and health.

- **Input:** all optional: `state` ("firing", "pending", "inactive", "recovering"), `health` ("ok", "error",
  "nodata"), `name_contains` (case-insensitive substring of the rule name, at most 100 characters). Invalid values are
  refused with the accepted list.
- **Example questions:** "Which alert rules are firing or pending?", "Are any alert rules failing to evaluate?",
  "What alerts are configured?"
- **Returns:**
  - The rule count by state and by health, over all alert rules.
  - "Showing N of M alert rules", where N match the filters.
  - Firing, pending, recovering and unhealthy rules in full: folder, group, severity, UID, last evaluation in UTC
    ("never" before the first one), `lastError` cut to 200 characters, summary, and up to 5 active alert instances
    with their labels (`__`-prefixed labels left out).
  - Inactive rules with health ok on one line each.
  - A field Grafana leaves out prints "not reported by Grafana" instead of failing, and such a rule prints in full.
    States and health are compared in lower case, and the ruler names `Alerting` and `Normal` read as `firing` and
    `inactive`. Recording rules are left out and counted.
- **How it queries:** `GET /api/prometheus/grafana/api/v1/rules` (the Prometheus-compatible rules API), which carries
  state and health. The provisioning API, still used by the weekly report, has neither.

## Grafana Dashboards (always enabled)

### grafana_get_dashboard

Fetch a Grafana dashboard by UID or name, optionally extracting a single panel.

- **Input:** `dashboard` (string — UID or name), `panel` (optional string — panel title, case-insensitive partial match)
- **Example questions:** "What panels does the Home Server dashboard have?", "What query does the CPU panel use?", "Show me the thresholds on the disk usage panel", "Why isn't the hostname filter working on this panel?"
- **Returns:** Full dashboard summary (panels, template vars, datasources, annotations, links) or single panel details (queries, thresholds, units, overrides, transformations)
- **Name lookup:** When `dashboard` contains spaces or doesn't look like a UID, the tool searches by name first via `/api/search`, then fetches the top result. If a UID-style string returns 404, it falls back to search. Every UID, including one
  taken from a search result, is percent-encoded in the request path, so it cannot reach another API path.

### grafana_search_dashboards

Search for Grafana dashboards by name.

- **Input:** `query` (string)
- **Example questions:** "What dashboards exist?", "Find the network dashboard"
- **Returns:** Matching dashboards with title, UID, folder, URL, tags

## Upgrade Status (always enabled)

### upgrade_status

Report what the Upgrade Advisor decided about container image upgrades, and which images are outdated. Read-only: it
never approves or deploys, and its module imports only the advisor's `store` and `models`, never the deploy code.

- **Input:** `container` (optional; letters, digits and `_ . -`, at most 128), `days` (int, default 30, 1–365; how far
  back to list deploys)
- **Example questions:** "Should I upgrade homepage?", "What did the upgrade advisor say about sonarr?", "Which
  containers have a newer image?"
- **Sources, fetched concurrently:**
  - The advisor's SQLite store at `UPGRADE_ADVISOR_DB_PATH`, opened read-only (`mode=ro`, no schema script): the last
    successful run, the latest verdict per container with that verdict's deploys, and other deploys in the last `days`.
  - The container-status exporter in Prometheus: `container_image_outdated` and `container_image_info`, filtered on
    `container_name` and joined on `exported_hostname` (the real host; the exporter's own `hostname` is `infra`).
- **Returns:** The last successful advisor run in UTC with its age. Then each latest verdict (`upgrade`, `hold` or
  `needs_you`), with running and candidate versions, review time and summary, and its deploys (outcome, trigger state,
  detail). Then other deploys in the window, and image freshness (newer image available with current and available
  versions, image, status, base image). With `container`, only that container. Without it, every reviewed container
  (newest verdict first, at most 50) and only the outdated images, with `N of M containers have a newer image`.
- **Errors:**
  - An empty `UPGRADE_ADVISOR_DB_PATH` prints `Upgrade Advisor not configured` and still shows the exporter data.
  - A configured path whose file is missing prints `Upgrade Advisor DB unavailable: file not found: <path>`. An
    unreadable file prints the SQLite error. The exporter data still shows in both cases.
  - A Prometheus failure prints `unavailable: <reason>` in the image freshness part and the advisor data still shows.
  - When neither source answers, the tool raises an error naming both reasons.

## Service Health (always enabled)

### service_health

Answer "is this service up?" in one call: five sources run concurrently and a fixed rule set turns them into one
verdict.

- **Input:**
  - `name` (1–128 characters: letters, digits, space and `. _ ( ) -`): the service, e.g. `jellyfin` or
    `Home Assistant`.
  - `window` (default `1h`, from `5m` to `7d`): how far back the restart count, the Gatus success ratio and the Loki
    error count look. A value outside the range, or not a duration, is refused with the accepted range.
- **Sources and matching (fixed):**
  1. **Gatus:** `gatus_results_endpoint_success` now and `avg_over_time(...[window])`. An endpoint matches when `name`
     equals its `name` label, or its `key` after the first `_` (Gatus builds the key from the lower-cased group:
     `apps_home-assistant` and `home-automation_home-assistant` both give `home-assistant`), ignoring case.
  2. **Containers:** `collect_containers(name=…, restart_window_seconds=<window>)` from `container_status`: a
     case-insensitive substring of the container name, with restarts counted over the window.
  3. **Blackbox probes:** `probe_success` whose `instance` (the probed URL) contains `name`, ignoring case.
  4. **Grafana alerts:** active alerts whose alert name, a label value (`container_name`, `exported_hostname`, ...) or
     summary contains `name`, ignoring case. An alert labelled `severity` `info` or `none` shows as `informational`
     and does not decide the verdict. An alert with no `severity` label does.
  5. **Loki errors:** `sum by (service_name) (count_over_time({service_name=~"(?i).*<name>.*",
     detected_level=~"error|err|fatal|critical|crit"}[window]))`. The name is regex-escaped, so `a.b(c)` matches only
     itself. Without `LOKI_URL` this source reads `unavailable: LOKI_URL not set`. No error lines reads `no match`.
- **Verdict (fixed rules):**
  - `DOWN`: a matched Gatus endpoint is failing now, or a matched container is not running.
  - `DEGRADED`: a matched container is unhealthy or restarted in the window, a Gatus success ratio is below 1 over
    the window, a matched probe's `probe_success` is 0 now (`probe <instance> failing now`), a matched Grafana alert
    not labelled `severity` `info` or `none` is active, or Loki counts error lines.
  - `UP`: at least one source matched and none of the above holds.
  - `UNKNOWN`: no source matched.
- **Example questions:** "Is jellyfin healthy?", "Has Home Assistant had problems in the last day?"
- **Returns:** The verdict line first, as `<VERDICT>: <name> over <window>: <reasons>`. `DOWN` and `DEGRADED` list
  the reasons that decided them; `UP` names the sources that matched; `UP` and `UNKNOWN` also name any unavailable
  source. Then one line per source: `ok: …`, `no match` or `unavailable: <reason>`.
- **Errors:** An HTTP or response failure in one source makes that source `unavailable` and the verdict still renders.
  The containers source is `unavailable` when `container_state` fails, or when the container exporter is stale (as
  `container_status` flags it: `up` is 0 or missing, or its last collection is over 5 minutes old). Stale states may
  be old, so they decide nothing: the line reads `unavailable: exporter STALE (<reasons>); last known: <containers>`,
  and the verdict line names Containers as unavailable, so stale data alone never reads `UP`. Any other failed
  container query is noted in its line (`ok: …; container_image_info unavailable: HTTP 500 - …`) and the containers
  still decide, so a container that is not running still gives `DOWN`. Any other exception propagates.

## Loki (enabled when `LOKI_URL` is set)

### loki_query_logs

Query Loki for log lines using LogQL.

- **Input:** `query` (LogQL string), `start` (default "1h") and `end` (default "now"): `now`, a duration back from now
  (`1h`, `-1h`, `now-1h`, `1h30m`), an ISO 8601 timestamp or Unix epoch seconds; `limit` (int, default 100, max 1000),
  `direction` ("forward" or "backward", default "backward")
- **Example questions:** "Show me recent logs from traefik", "What errors occurred on the media VM in the last 6 hours?"
- **Returns:** Each stream's labels once as a `# hostname=..., service_name=...` header, then `[YYYY-MM-DD HH:MM:SSZ] text`
  lines (each line cut at 500 characters). Output stops at `limit` lines or 60,000 characters and then says
  `showing N of M lines`.
- **Note:** An empty result names the window and says a valid selector can be quiet: widen `start`, or check values with
  `loki_list_label_values`. It does not blame the selector.

### loki_metric_query

Run a LogQL metric query against Loki to count, rate, or aggregate logs. Returns numeric results, not log lines.

- **Input:** `query` (LogQL metric query), `start` (relative or ISO, default "1h"), `end` (relative or ISO, default
  "now"), `step` (optional, e.g. "5m" — if provided, runs range query; if omitted, runs instant query)
- **Example questions:** "Which host has the most logs today?", "What is the error rate per service?", "How many warnings
  in the last hour?"
- **Returns:** For instant queries: series sorted by value descending. For range queries: time series per series with
  timestamps and values.
- **Note:** `count_over_time`, `rate`, `sum by`, `topk` are LogQL functions that run against Loki — never send them to
  Prometheus tools.

### loki_list_label_values

List available values for a Loki label.

- **Input:** `label` (a Loki label name, `^[A-Za-z_][A-Za-z0-9_]*$`, e.g. "hostname", "service_name"; anything else is rejected before a request is sent), `query` (optional LogQL stream selector to scope results),
  `start` (default `"6h"`, Loki's own default), `end` (default `"now"`); both take the same forms as `loki_query_logs`
  and reach Loki as nanosecond `start`/`end`
- **Example questions:** "What services are running on the infra VM?", "What hostnames send logs?"
- **Returns:** Sorted list of values for the given label, headed with the range, e.g. `Found 31 values for label
  'container' in the last 6h:`. At most 200 values print, with `showing 200 of M`.
- **Note:** Only values with log lines in the range are listed. A quiet container is absent from the default 6h, so
  widen `start` (e.g. `7d`) before concluding something ships no logs.

### loki_correlate_changes

Search for significant log events around a reference time for change correlation.

- **Input:** `reference_time` (ISO timestamp or "now"), `window_minutes` (int, default 30), `hostname` (optional filter),
  `service_name` (optional filter)
- **Example questions:** "What changed before this alert fired?", "Show me what happened around 2pm on the infra VM"
- **Returns:** A header (UTC window, filters, counts, warnings), then a chronological timeline (`[YYYY-MM-DD HH:MM:SSZ]`,
  oldest first) and a summary by service. Three queries run concurrently:
  - **Error and warning lines:** `detected_level=~"error|err|fatal|critical|crit|warn|warning"` (the shared
    `ERROR_LEVELS` and `WARN_LEVELS`), newest 200 first (`direction=backward`). The `docker-events` stream is left out.
  - **Line count:** an instant query `sum(count_over_time(<error selector>[<window>s]))` at the reference time gives
    the total M. When the 200-line cap cuts the result the header says `showing newest N of M error/warn lines`. If
    the count fails the header leaves out M and gives the reason. A failed count does not mark the timeline
    incomplete.
  - **Container lifecycle events:** the newest 100 matching lines of the `{service_name="docker-events"}` stream
    (`docker events` JSON). Only `Type=container` with action `start`, `stop`, `restart`, `die`, `kill`, `oom` or
    `health_status: unhealthy` counts, shown as e.g. `die exitCode=137` or `kill signal=15`. Ordinary log lines that
    contain "started" are not events. With `service_name`, an event counts when the container name or its Compose
    service equals it. A returned line that is not docker events JSON is counted in the header.
- **Failures:** if one query fails the header says `WARNING: <which> query failed: <reason>; the timeline is
  incomplete`. If both fail the tool returns an error.
- **Quoting:** `hostname` and `service_name` are LogQL-quoted (`promql_string`), so a quote or backslash cannot change
  the query.

## Proxmox VE (enabled when `PROXMOX_URL` is set)

### proxmox_list_guests

List all VMs and containers on the Proxmox node.

- **Input:** `guest_type` (optional, enum `"qemu"` or `"lxc"`; anything else is rejected)
- **Example questions:** "What VMs are running?", "List all containers", "How many guests are there?"
- **Returns:** VMID, name, type (VM/CT), status, vCPUs, RAM, CPU usage. For stopped guests, shows config
  allocations with a note that no host resources are consumed (CPU% is omitted since it's zero)

### proxmox_get_guest_config

Get the full configuration of a specific VM or container.

- **Input:** `name` (string, preferred — auto-resolves VMID and type) OR `vmid` (integer) + `guest_type` (enum `"qemu"` or `"lxc"`, default
  `"qemu"`)
- **Example questions:** "What disks does VM 100 have?", "Show the config for jellyfin"
- **Returns:** Grouped config: compute (CPU/RAM), disks, network, boot/OS settings
- **Name lookup:** When `name` is provided (e.g. "immich"), the tool lists all guests to resolve the correct VMID and
  type (qemu/lxc) automatically. This avoids needing to call `proxmox_list_guests` first.

### proxmox_node_status

Get overall status of the Proxmox host node.

- **Input:** none
- **Example questions:** "How is the Proxmox server doing?", "What PVE version is running?"
- **Returns:** CPU (node_exporter 5-minute average from Prometheus, or `unavailable: <reason>`), CPU (PVE instant
  sample), memory, root FS, load average, uptime, PVE version, kernel

### proxmox_list_tasks

List recent Proxmox tasks (migrations, backups, snapshots, etc).

- **Input:** `limit` (int, default 20, 1–50), `errors_only` (bool, default false)
- **Example questions:** "Any recent failed tasks?", "Is a migration running?"
- **Returns:** Task type, status, user, start/end time, guest ID

## TrueNAS SCALE (enabled when `TRUENAS_URL` is set)

All TrueNAS tools, and the TrueNAS half of `hdd_power_status`, speak JSON-RPC 2.0 over a websocket at
`wss://<host>/api/current` (`src/agent/tools/truenas_rpc.py`). Each tool call opens one connection, logs in once with
`auth.login_ex` (mechanism `API_KEY_PLAIN`, `TRUENAS_USERNAME` plus `TRUENAS_API_KEY`) and closes it. The REST API they
used before is deprecated in TrueNAS 25.04 and removed in 27.

- **TLS only:** `TRUENAS_URL` must be `https://` or `wss://`; the client always connects over `wss://`. With any other
  scheme every TrueNAS tool, `hdd_power_status` and the `/health` check refuse to send the API key and open no
  connection: "TrueNAS URL must be https (or wss); refusing to send the API key over a plain connection". TrueNAS
  revokes a key it sees sent over plain `ws://`.
- **Login failures say why:** "TrueNAS login failed (AUTH_ERR): check TRUENAS_API_KEY, and that TRUENAS_USERNAME names
  the user the key belongs to", and likewise for `EXPIRED`, `OTP_REQUIRED` and `REDIRECT`. An empty `TRUENAS_USERNAME`
  is refused before connecting.
- **Errors:** an API error reads "TrueNAS API error: `<method>`: `<errname>` - `<reason>`"; a timeout names the method.

### truenas_pool_status

Get ZFS pool health and dataset space usage from TrueNAS.

- **Input:** none
- **Example questions:** "Is the tank pool healthy?", "How much space is left on the NAS?", "Any degraded pools?", "How
  big is my photos dataset?", "How much space does tank/media use?"
- **Returns:** Pool status (ONLINE/DEGRADED/FAULTED), health flag, size/used/free space, disk topology, per-dataset
  used/available for each top-level dataset

### truenas_list_shares

List NFS and SMB shares configured on TrueNAS.

- **Input:** `share_type` (optional: "nfs" or "smb"), `include_sessions` (bool, default false: also lists active SMB
  sessions from `smb.status("ALL")`, the level that lists each session's shares)
- **Example questions:** "What NFS shares exist?", "Is the document-store share enabled?", "Who is connected to the
  SMB shares?"
- **Returns:** Share path, enabled/disabled status, read-only flag, allowed networks/hosts, comments, and with
  `include_sessions` the connected SMB clients and their shares. If TrueNAS cannot list the sessions, the answer says
  "Active SMB sessions: unavailable: <reason>" and still lists the shares.

### truenas_snapshots

Report ZFS snapshot counts, periodic snapshot tasks with their last run, and replication tasks on TrueNAS.

- **Input:** `dataset` (optional, e.g. "tank/media"), `list_snapshots` (bool, default false; needs `dataset`), `limit`
  (int 1–200, default 50; how many of the newest snapshots `list_snapshots` shows)
- **Example questions:** "When did the tank/media snapshot task last run?", "How many snapshots does tank have?", "Is
  replication running?", "What snapshot schedules exist?"
- **Returns:**
  - The snapshot count per pool.
  - Each periodic snapshot task: last run (state and UTC time with age, or "not reported by TrueNAS"), schedule,
    retention, recursive flag, and the count for its dataset. That count covers the dataset itself, not its children.
  - Each replication task: its state and the time of that state.
  - With `dataset`: that dataset's own count and its pool's.
  - With `list_snapshots=true`: the dataset's snapshots, newest first by creation time, with "showing newest N of M".
  - A count or listing that fails prints "unavailable: <reason>" and the rest still prints.
- **Speed:** Last-run times are fast. A count can take up to about 10 s when the pool's disks are asleep (10 s timeout each); a count that times out prints "unavailable" and names standby. Each count logs `snapshot_count kind=<pool|dataset> name=<name> outcome=<ok|error> duration_ms=<n>`, so a slow call names its slow count in Loki. The listing takes about 20 s (45 s timeout), so it runs only when asked.
- **How it queries:** one session runs `pool.snapshottask.query`, `replication.query` and `pool.query`, then the
  counts: `pool.snapshot.query` with the filter `[["pool", "=", <p>]]` or `[["dataset", "=", <d>]]` and the option
  `{"count": true}`, which returns an integer. The listing is `pool.snapshot.query` with the dataset filter and
  `{"extra": {"properties": ["creation", "used"]}}`, no limit, sorted in the tool by creation time (`createtxg` is a
  string, so it is never the sort key).
- **Across TrueNAS versions:** 25.04 names the snapshot query `zfs.snapshot.query`, 25.10 renamed it
  `pool.snapshot.query` and kept both, and 26 dropped the old name. The tool tries `pool.snapshot.query`, falls back
  to `zfs.snapshot.query` on "Method does not exist" (-32601), and tries the name that last answered first.

### truenas_system_status

Get TrueNAS system information, alerts, running jobs, and disk inventory.

- **Input:** none
- **Example questions:** "Any TrueNAS alerts?", "What version is TrueNAS running?", "What disks does TrueNAS have?"
- **Returns:** Version, hostname, uptime, hardware, active alerts, running jobs with progress, disk inventory

### truenas_apps

List apps installed on TrueNAS SCALE with their running state.

- **Input:** none
- **Example questions:** "What apps are running on TrueNAS?", "Is Alloy running?", "Is the disk-status-exporter
  deployed?"
- **Returns:** App name, state (RUNNING/STOPPED/DEPLOYING), version, upgrade availability

## HDD Power Status (enabled when `TRUENAS_URL` and `PROMETHEUS_URL` are set)

### hdd_power_status

Complete HDD power status summary: current state, human-readable disk names, and transition history.

- **Input:**
  - `duration` (string, default `"24h"`) — time window for stats and transition history. Examples: `"1h"`, `"6h"`,
    `"12h"`, `"24h"`, `"3d"`, `"1w"`.
  - `pool` (string or null, default `null`) — optional ZFS pool name filter (e.g. `"tank"`, `"backup"`). If omitted, all
    HDD pools are included.
- **Example questions:** "Which HDDs are spun up?", "Are the backup pool drives spun down?" (`pool='backup'`), "How many
  state changes in the last 12 hours?" (`duration='12h'`), "Were the tank HDDs active this week?"
  (`duration='1w', pool='tank'`), "What fraction of the last 6h were my drives in standby?" (`duration='6h'`)
- **Returns:** Per-disk power state (standby, idle, active_or_idle, idle_a/b/c, active, sleep, error, unknown) with
  model, size, serial, pool. Change counts and time-in-state percentages for the requested duration. All power state
  transitions in chronological order per disk, with exact timestamps and from/to state labels. Automatically
  cross-references Prometheus `disk_power_state` with TrueNAS disk inventory, enriches pool assignments from `pool.query`
  topology (since `disk.query` returns pool as null). If the inventory cannot be read, the answer starts with
  "TrueNAS disk inventory unavailable (<reason>); showing device IDs only." Fetches range data once and computes both stats and transitions from
  the same data. Uses progressive widening (skipping already-covered windows) to find transitions beyond the requested
  duration. Prometheus and TrueNAS API calls are parallelized using `asyncio.create_task`.

## Proxmox Backup Server (enabled when `PBS_URL` is set)

### pbs_datastore_status

Get storage usage for all PBS datastores.

- **Input:** none
- **Example questions:** "How much backup space is left?", "Is the backup store full?"
- **Returns:** Datastore name, total/used/available space, usage%, last GC status

### pbs_list_backups

List backup groups in a PBS datastore.

- **Input:** `datastore` (optional, defaults to `PBS_DEFAULT_DATASTORE`; letters, digits, `.`, `_`, `-`, up to 64
  characters, not starting with `.` or `-`; anything else is refused before any request)
- **Example questions:** "When was VM 100 last backed up?", "Which VMs are being backed up?"
- **Returns:** Backup type (VM/CT/Host), ID, snapshot count, last backup as a UTC date with its age (`2026-11-10 22:13:20Z (1d ago)`), owner

### pbs_list_tasks

List recent PBS tasks (backup jobs, GC, verification).

- **Input:** `limit` (int, default 20, 1–50), `errors_only` (bool, default false)
- **Example questions:** "Did last night's backup succeed?", "Any failed backup tasks?"
- **Returns:** Task type, status, user, start/end time (UTC, `YYYY-MM-DD HH:MM:SSZ`), worker ID

## Change Timeline (enabled when `UPGRADE_ADVISOR_DB_PATH`, `PROXMOX_URL` or `LOKI_URL` is set)

### what_changed

List what changed over a window ending now, as one timeline merged from three sources. Read-only, and refused in the
public demo (it reads the advisor's local database). Like `upgrade_status`, its module imports only the advisor's
`store`, never the deploy code.

- **Input:** `since` (default `24h`; a duration, RFC3339 or epoch seconds, at most 7 days back, never in the future),
  `host` (optional; letters, digits, space and `_ . -`, at most 64)
- **Example questions:** "What changed since yesterday?", "Did anything change on media this week?", "What happened
  before this alert?"
- **Sources, fetched concurrently:**
  - **Upgrade deploys:** the advisor's store at `UPGRADE_ADVISOR_DB_PATH`, read-only: each deploy started in the
    window, with its container, running and candidate versions, outcome and detail. A deploy records no host, so
    `host` never filters it.
  - **Proxmox tasks:** `GET /nodes/{node}/tasks` with `since`, `source=all` (running tasks too) and `limit=500`, plus
    the node's qemu and lxc lists to name each task's guest. With `host`, a guest's task is kept when its name matches
    (compared with `host_key`), and a task with no guest is kept when `host` names the node.
  - **Container events:** the newest 500 lines of the `docker-events` stream in Loki over the window, filtered on
    `hostname` with `host`, parsed as `loki_correlate_changes` parses them (`start`, `stop`, `restart`, `die`,
    `kill`, `oom`, `health_status: unhealthy`).
- **Returns:** A header with the UTC window, the host and one line per source (its count, `not configured`, or
  `unavailable: <reason>`, and a note when a read cap was reached). Then the timeline, oldest first, each line
  `[time] [deploy|proxmox|container] <what>`, at most the newest 150 changes.
- **Errors:**
  - A bad `since`, one in the future or one more than 7 days back is an error naming the accepted forms or the limit.
  - A source that fails prints `unavailable: <reason>` and the others still show. When the guest lists fail, task
    lines lose their guest names; with `host` the Proxmox source is unavailable instead, since no task can be matched.
  - When every configured source fails, or none is configured, the tool raises an error naming each reason.

## Agent Memory (enabled when `MEMORY_DB_PATH` is set)

### memory_search_incidents

Search past incidents recorded in the agent's memory store.

- **Input:** `query` (optional keyword), `alert_name` (optional exact match), `service` (optional substring), `limit`
  (int, default 10, 1–50)
- **Example questions:** "Has this HighCPU alert happened before?", "What incidents involved traefik?"
- **Returns:** Matching incidents with title, description, root cause, resolution, severity, and status

### memory_record_incident

Record a new incident in the agent's memory store.

- **Input:** `title` (string), `description` (string), `alert_name` (optional), `root_cause` (optional), `resolution`
  (optional), `severity` (info/warning/critical, default info), `services` (comma-separated, default empty)
- **Example use:** After identifying a root cause during investigation, record it for future reference
- **Returns:** Confirmation with incident ID

### memory_get_previous_report

Retrieve the most recent archived weekly reliability report(s).

- **Input:** `count` (int, default 1, max 10)
- **Example questions:** "What did last week's report say?", "Show me the last 3 reports"
- **Returns:** Full report markdown (count=1) or summary with key metrics (count>1)

### memory_check_baseline

Check whether a metric value is within the normal range based on computed baselines.

- **Input:** `metric_name` (string), `current_value` (float), `labels` (optional JSON string)
- **Example questions:** "Is 85% CPU normal for the media VM?"
- **Returns:** Baseline statistics (avg, p95, min, max) and assessment (WITHIN NORMAL RANGE / ABOVE P95 / BELOW MIN)

## RAG (always enabled)

### runbook_search

Search operational runbooks for procedures, troubleshooting steps, and architecture docs.

- **Input:** `query` (string), `num_results` (int, default 4, 1–10)
- **Description:** built at startup from the documents the index is built from (`runbooks/` and each
  `EXTRA_DOCS_DIRS` entry): it names how many there are and lists each one's title (its first H1, else its file name).
- **Example questions:** "How do I restart the DNS stack?", "What's the procedure for NFS issues?"
- **Returns:** Relevant runbook chunks, each headed with its source, title, section and relevance score
- **Errors:** No match in a populated index returns a "no relevant runbook content" answer. Every failure raises
  `ToolException`, so `/mcp` returns an `isError` result and the call counts as an error: an index not built yet
  (`the runbook index is not built yet`), an empty index (`the runbook index is empty`), and an unreadable store or a
  failed embedding call (`Runbook search failed (<class>): ...`). The chat agent gets the same message as text.
  `/health` marks `vector_store` unhealthy when the store is missing or empty. A search that races a rebuild retries
  once on the new collection.

## Conversation History (MCP server only)

These tools are registered on `/mcp` only, never in the agent loop, and only when `CONVERSATION_HISTORY_DIR` is set.
They let MCP clients (e.g., Claude Code) browse past conversations the deployed agent has had via the web UI or API.

### sre_agent_list_conversations

List recent conversations, most-recently-updated first.

- **Input:** `limit` (int, default 20, 1–100)
- **Returns:** Session ID, title, timestamps, turn count, model, provider

### sre_agent_get_conversation

Retrieve the full dialogue for a specific conversation.

- **Input:** `session_id` (1–64 letters, digits, `_` or `-`, e.g. "abc12345". Wildcards and paths are refused)
- **Returns:** Full conversation JSON with all user/assistant turns and timestamps
- **Note:** Use `sre_agent_list_conversations` first to find the session ID
