# Opus 5.5 against Opus 4.6 on the eval suite

> Purpose: the evidence for whether the agent's default model should move from `claude-opus-4-6` to
> `claude-opus-5-5` (improvement plan unit W5), and the decision.

## 1. Method

`make eval` (33 cases, mocked HTTP, Haiku 4.5 judge), once per model, sequentially, with `ANTHROPIC_MODEL` set. Each
log's `LLM model:` line confirmed the model. The runner reports no cost or per-case latency, so only wall time per run
is recorded. Cases that failed on one model only were re-run once on that model (`--case`).

## 2. Result

| | Opus 4.6 | Opus 5.5 |
| --- | --- | --- |
| First run, passed | 25/33 | 23/33 |
| Tool selection / answer quality | 32/33 / 25/33 | 32/33 / 24/33 |
| Wall time | 1571 s | 1677 s |
| Passed after re-runs | 27/33 | 28/33 |

Failed on both: `memory-baseline-check`, `prom-container-state`, `prom-vm-count`.

| Case | 4.6 | 5.5 |
| --- | --- | --- |
| `diagnostic-service-failure`, `prom-disk-pressure` | fail, then pass | pass |
| `loki-recent-errors`, `pbs-backup-status`, `prom-empty-results` | fail, then fail | pass |
| `cross-tool-alert-investigation`, `elapsed-time-arithmetic`, `memory-incident-search`, `memory-previous-report`, `prom-fan-speeds` | pass | fail, then pass |
| `prom-range-query` | pass, pass | fail, fail |
| `prom-search-metrics` | pass, pass | fail, fail (tools and answer) |

## 3. Decision

Not switched. The pass count is not worse (28 against 27), but two cases pass on 4.6 in both runs and fail on 5.5 in
both. In each failing 5.5 run the model made extra Prometheus calls, hit the eval mock's `503 unmocked` fallback, then
told the user the tools were "returning data I don't trust" or "aren't working properly" and withheld or hedged a
correct answer. `prom-search-metrics` also called the forbidden `prometheus_instant_query`. The 503s are a mock gap (the
eval mocks have no response for the queries 5.5 added), but the reaction is a real behaviour difference: 5.5 distrusts a partly failing
tool set more than 4.6 does. The rule set for this unit (no case that passes reliably on 4.6 fails reliably on 5.5)
therefore says stop, so no code or default changed. 5.5 was also not faster: the full
suite took 1677 s against 1571 s (+7%), so the switch would not have helped answer latency. The Opus 5.5 price is also not added to
`COST_PER_TOKEN`; its `claude-opus-4` entry ($15 / $75) is a LangChain-path estimate and the SDK path uses the cost the
CLI reports.

**Correction (2026-12-20, later the same day, #111):** the cause given above is wrong. 503s did not make 5.5
distrust the tools; the mock data did. In `prom-range-query` the only 503 was `scrape_targets`: the range mock
returned the same jellyfin series for every query, stamped January 2024 against a December 2026 clock, and 5.5 said
the data "doesn't line up" (the judge quoted "old timestamps"). In `prom-search-metrics` the search mock returned
the same four names for every term, so 5.5 decided the search was broken and only then called
`prometheus_instant_query`, which hit the 503 fallback. Both mocks now answer from the request (`docs/eval-quality.md`,
the #111 history entry), and the comparison is to be run again on them. The decision above stands until that re-run.

**Re-run (2026-12-21):** done on the new mocks; the decision stands (§5).

## 4. Next step if wanted (superseded by §5)

Either accept the two failures as mock noise and switch (the pass count favours 5.5), or add mocks for the extra
queries 5.5 makes in those two cases and re-run. The 5.5 run cost was not measured.

## 5. Re-run on the realistic mocks (2026-12-21, #111)

Same method, on main after #122 (both mocks answer from the request). `prom-range-query` was re-run once more after
#126, whose mocks also answer the other query spellings models send.

| | Opus 4.6 | Opus 5.5 |
| --- | --- | --- |
| First run, passed | 25/33 | 24/33 |
| Tool selection / answer quality | 32/33 / 25/33 | 33/33 / 24/33 |
| Wall time | 1778 s | 1476 s |
| Passed after re-runs | 27/33 | 28/33 |

`prom-search-metrics` now passes on both. Failed on both, so not re-run: `memory-previous-report`,
`prom-container-state`.

| Case | 4.6 | 5.5 |
| --- | --- | --- |
| `alert-explain-high-cpu`, `memory-baseline-check`, `pbs-backup-status` | fail, then fail | pass |
| `loki-recent-errors`, `prom-disk-pressure` | fail, then pass | pass |
| `cross-tool-alert-investigation`, `memory-incident-search`, `prom-vm-count` | pass | fail, then fail |
| `diagnostic-service-failure`, `loki-log-volume`, `truenas-pool-health` | pass | fail, then pass |
| `prom-range-query` (re-run on #126 mocks) | fail, then fail | fail, then pass |

**Decision: not switched; production stays on `claude-opus-4-6`.** 5.5 again passes one more case after re-runs (28
against 27), but three cases that pass on 4.6 fail twice on 5.5, which the rule forbids. `cross-tool-alert-investigation`
and `memory-incident-search` passed on 4.6 in both comparisons and failed on 5.5 in three of four runs. In
`memory-incident-search` 5.5 said the alert had no earlier occurrence when the incident record showed one, a real
miss. 4.6 has its own steady failure (`pbs-backup-status`, four of four), so neither model is better across the
board. Wall time favoured 5.5 this time (−17%) after favouring 4.6 by 7% in the first comparison, so it decides
nothing.

Three results come from the harness, not the models, and are filed as follow-ups:

- 4.6's last `prom-range-query` failure: the model quoted the tool's 45.5% peak and 33.3% average, which the tool
  computed over the filled series that `relative_times` serves, while the judge saw only the five listed points.
- 5.5's `prom-vm-count`: it called the data "mock" and did not trust it; the catch-all body `{"error": "unmocked"}`
  says as much.
- `memory-previous-report` and `prom-container-state` fail on both models for the same invented values, which points
  at mock data the judge cannot see.
