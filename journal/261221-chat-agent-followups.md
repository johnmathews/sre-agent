# Follow-ups from the chat agent accuracy and speed run

> Purpose: what was fixed for #108–#115 (tracked by #117, PRs #119–#128 and the wrap-up PR), what was observed in production, and
> what was left.

## 1. Three causes were wrong

The evaluation (run `manual-20261220T220501Z`) re-checked each issue before planning. Three issues had the wrong
cause in their bodies, and the bodies were corrected before work started:

- **#108 (confirmed, real CLI probe):** the SDK's CLI sends one AssistantMessage per content block, all with the same
  message id. So the metrics counted one "call" per block, and AssistantMessage usage is the `message_start`
  placeholder, not the final output.
- **#109 (strongly supported, Prometheus):** the slow `truenas_snapshots` calls lined up with the backup pool's disks
  waking from standby (`disk_power_state` 0 until 20:57:00Z, active by 20:58). Slow snapshot queries had been the
  first guess.
- **#111 (confirmed, eval log):** Opus 5.5 did not distrust the tools because of 503s. It distrusted the mock data:
  the series were stamped January 2024 against a December 2026 clock, and the search mock gave the same four names
  for every term.

## 2. What changed

- **#121, closes #108:** a call closes on a main-session AssistantMessage with a new message id, or at the end. Final
  output comes from the `message_delta` stream event. A path with no stream events (invoke, the demo) prints
  `output=-`. The real CLI gave `sdk_call n=1 output=131`, then `n=2 output=135`, and `sdk_request calls=2`.
- **#120, closes #109:** each snapshot count is bounded at 10 s and logs its kind, name, outcome and duration. A
  production call logged 1373 ms overall, with the slowest count at 879 ms (backup).
- **#119, closes #113:** `pytest_configure` blocks `.env` from collection onwards unless `--run-e2e`.
- **#123, closes #112, part of #110:** each tool ends when its own `ToolResultBlock` arrives, keyed on the tool-use
  id. Streamed answer text is no longer repeated as a status line. A real CLI run ended two parallel tools at their
  own results (6264 ms and 6325 ms); a `RateLimitEvent` ended nothing.
- **#124, closes #110:** tool events carry an optional `tool_id`: the tool-use id on the SDK path, the run id on
  LangGraph. The web store times each tool from its own start. The new Playwright case failed on the old code
  (`(2s)` where `(3s)` was due).
- **#125, closes #114 and #115:** seven no-op `ClaudeAgentOptions` test patches and two dead demo option lines are
  removed. `tests/test_demo_isolation.py` fails when `isolated_options` lets a built-in tool through, so it guards
  the demo.
- **#122 and #126, part of #111:** eval mocks can answer from the request: `params` match as regular expressions,
  `relative_times` fits timestamps to the requested window, `filter_by_match` filters the search mock, and `{{now}}`
  stamps the request time. respx keeps one route per distinct pattern, so the regex match is a pattern of its own.
  #126 came after the first re-run, when 4.6 sent five other spellings of the jellyfin CPU query and got nothing.
- **#127 (asked for mid-run):** in document view the input row was `max-w-3xl` under a `max-w-5xl` column. It now
  follows the column in both view modes.
- **Wrap-up review (this PR):** a fresh review of all ten PRs together found two Low bugs, both fixed with tests that
  failed first.
  - Text a response wrote after its tool use stayed in the answer bubble, and the next API call's text ran on from it
    (from #123). A `message_start` after streamed text now withdraws it, as a tool use does.
  - A call cut off before `message_delta` logged the `message_start` placeholder as its output. It now logs
    `output=-`.
  - Suspected, not observed: a CLI retry after streamed text would have shown both attempts' text. The first fix
    covers it.
- **#128, closes #111:** the comparison re-run. Production stays on `claude-opus-4-6`
  (`journal/261220-opus-5-5-eval-comparison.md` §5).

## 3. Production

- **Confirmed:** sre-agent restarted at 23:35Z after the last server merge, and sre-webapp at 00:02:47Z after the
  last web build (container_status).
- **Confirmed:** the per-count `snapshot_count` lines appear in Loki.
- **Not observed:** the new `sdk_call` lines in production. No web UI question reached the agent between the
  deploy and this entry (Loki, `{service_name="sre-agent"} |~ "sdk_call|sdk_request"`, empty since 22:46Z). The
  check is a web UI question, then that query.

## 4. What is deliberately not done

- **Pool selection in `truenas_snapshots` (#109):** the counts still include the backup pool, whose disks wake from
  standby. John chose timeout and timing only.
- **Switching the model:** the decision rule kept 4.6. The production model lives in the private home-server repo,
  which John changes himself.
- **Eval harness defects found by the re-run:** filed as #130, not fixed, so the comparison stays on the mocks it
  was scored on.
- **Smaller follow-ups:** search case-sensitivity (#129), the status row with parallel tools, the power-consumption
  mock and a TrueNAS timeout type (#131), and the stale `runbook_search` description (#118).
