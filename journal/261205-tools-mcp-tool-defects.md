# Four MCP tool and metric defects (#52)

#52 listed five narrow defects. The first, `runbook_search`'s errors, shipped as W8
(`261205-tools-runbook-search.md`); this entry covers the other four (unit W6).

## Changes

- **A malformed `CF_ACCESS_TEAM_DOMAIN` is caught at startup.** The shape check ran only per request, so a domain with
  a scheme or a path passed the startup "configured" test and every `/mcp` call got 403. `src/upgrades/access.py`
  now has `team_domain_problem()`, used by the per-request check and by `mcp_access_config()`. `enforce` with a
  malformed domain logs one ERROR naming the problem and answers 503 "misconfigured", as for an empty one. `log` warns
  and checks nothing. The startup log never prints the value.
- **The SDK path counts a cancelled request and a failed token step as LLM errors.** The `/ask` timeout
  (`asyncio.wait_for`) cancels the query, and `CancelledError` is not an `Exception`, so it left no LLM count.
  `ensure_valid_token()` ran outside the `try`. A small context manager, `_llm_error_if_interrupted`, now wraps the
  token check and `invoke_sdk_agent`'s query loop. `stream_sdk_agent` gets an `except CancelledError` before its
  existing handler. Each records one error and re-raises. `ensure_valid_token()` swallows its own `Exception`s, so in
  practice the token step is counted when it is cancelled.
- **A stale container exporter makes `service_health`'s Containers source unavailable.** "exporter STALE" used to be
  a note on the Containers line, and stale states still decided the verdict. Stale data could read `UP`, or `DOWN`
  for a container that has since started. Now the line reads `unavailable: exporter STALE (<reasons>); last known:
  <containers>`, the containers decide nothing, and the verdict line names Containers as unavailable. With no exporter
  data at all (no `up` series), Containers reads unavailable rather than "no match".
- **`scrape_targets(job=...)` filters on the `job` label only.** It also sent `job` as `scrapePool`, so a target whose
  relabelled `job` differs from its pool's name was dropped before the local filter saw it. The request now asks for
  all active targets; a homelab has around a hundred.

## Verified

- Each item's new test failed first: 1 (team domain), 7 (SDK, both paths, cancelled query, `/ask` timeout, token
  step raising and cancelled), 4 (stale exporter), 1 (scrape pool).
- Then the touched files passed: 355 across the access, SDK, service health, container, scrape target, demo isolation
  and tool-reference tests. The demo exporter writes a fresh collection timestamp, so the demo is unaffected.
  `make lint` and `make typecheck` clean. The full suite runs in the batch.
