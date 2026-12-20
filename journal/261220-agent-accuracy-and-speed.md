# Chat agent: a guessed location and a slow answer

> Purpose: what was found and changed after the web chat agent called the Minecraft server "a TrueNAS app" and took
> over a minute per answer (PRs #102–#107 and #116), with the production evidence.

## 1. The report

In the web UI the agent said the Minecraft server "runs as a TrueNAS app". It is Proxmox LXC 118, tagged `docker` and
`games`. Answers took 64–72 s in production, with the tools finishing in 13–21 s. Three questions wrote 456,918
prompt-cache tokens and produced 2,086 output tokens, costing $5.65.

## 2. Accuracy

- **Cause (confirmed, eval):**
  - `container_status` returned an empty result for "minecraft" with nothing about which hosts it covers.
  - The prompt banned invented numbers but not invented placement, so the model filled the gap.
  - On `claude-opus-4-6`, the old prompt failed the new eval case 2 of 2 times.
- **#102:** an empty name match now runs one `pve_guest_info` lookup. It names the matching Proxmox guest (type, id,
  node, status, tags) and lists the covered hosts.
- **#105:** a prompt rule, "State only what a tool showed", plus the guest's Proxmox tags and the eval case
  `service-location-not-guessed`, which passed 2 of 2 with both.
- **#116:**
  - The guest line says the guest "is not among the hosts container_status reports (only hosts with a running
    Portainer agent report)". The old wording, "has no container-status coverage", gave a cause the data does not
    show when a host's agent is only down.
  - `name` rejects control characters.

## 3. Speed

- **Cause (confirmed locally, strongly supported in production):** the Agent SDK's CLI loaded the host's whole Claude
  Code setup.
  - On a Mac that was 425 tools: 33 MCP servers, 99 skills, plugins and every claude.ai connector.
  - The first API call of a question wrote 259,138 cache tokens.
  - The timestamp in the system prompt was suspected first. It was not the cause.
- **#106:** every `ClaudeAgentOptions` comes from `isolated_options` (`src/agent/sdk_isolation.py`).
- **#104:** answer text streams to the UI as `answer_delta` events. `answer_reset` withdraws text that turned out to
  come before a tool call.
- **#116:** auto-scroll no longer pulls a reader who scrolled up back to the bottom on every chunk.
- **#103:** per-call `sdk_call` lines, an `sdk_request` summary, `tool_call` lines for docs-MCP calls, and latency
  buckets up to 300 s.

Production after #106 (2026-12-20, web UI):

```console
20:56:41Z sdk_init tools=42 mcp_servers=docs:connected,sre:connected skills=0 plugins=4
20:56:49Z sdk_request calls=2 elapsed_ms=9000 first_message_ms=4004
21:00:05Z sdk_request calls=20 elapsed_ms=169242 first_message_ms=3327
```

- "is the minecraft server happy?": 9.0 s and about 27k cache-write tokens. Before, the same question took 64–72 s
  and wrote about 152k. The answer streamed in the browser (seen by John).
- "what stopped my truenas tank HDDs spinning down last night?": 169 s, about 10 model turns and 21 tool calls.
  `truenas_snapshots` alone took 24.1 s. The rest is model time, 10–20 s per turn.
- The pre-fix production tool surface was never logged, so the production cause is strongly supported (cache writes
  fell 5–6× and W7 was the only change to the tool surface), not observed.

## 4. Security

The agent ran with `permission_mode="bypassPermissions"`, which approves any loaded tool whatever `allowed_tools` says
(Agent SDK permissions docs). On the Mac, the loaded tools included claude.ai Gmail send and Slack post. #106 switched
to `dontAsk`, so `mcp__sre__*` and `mcp__docs__*` are a real allow-list. Whether the production container loaded such
connectors before is unknown.

## 5. Model

Opus 5.5 against Opus 4.6 on the full eval suite (#107, `journal/261220-opus-5-5-eval-comparison.md`):
- **Pass counts:** 28/33 against 27/33 after re-runs.
- **Regressions:** two cases pass 2/2 on 4.6 and fail 2/2 on 5.5.
- **Speed:** the suite ran 7% slower on 5.5.

The default stays `claude-opus-4-6`.

## 6. What is deliberately not done

- **No model switch:** see §5. A switch to a faster model (Sonnet) was not tried, because John chose accuracy over
  cost and speed.
- **Long investigations stay slow:** a 10-turn question still takes minutes. The streamed text and progress lines
  make the wait visible, but the model time per turn is unchanged.
- **The output-token and call counts in `sdk_call`/`sdk_request` are wrong** with partial messages. They were left
  for a follow-up because the cache counts, which carried the diagnosis, are right.
- **Follow-ups:** filed as GitHub issues #108 (token and call counts, medium), #109
  (`truenas_snapshots` 24 s), #110 (`tool_end` before the tool runs), #111 (eval mocks for the Opus 5.5 comparison),
  #112 (answer's first line repeated as a status line), #113 (runbook test with a `.env`), #114 (stale test patches)
  and #115 (redundant demo lines).
