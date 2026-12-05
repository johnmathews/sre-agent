# ADR-0010: The memory store is on

**Status:** Accepted. **Date:** 2026-12-05. Supersedes [ADR-0005](0005-the-memory-store-stays-off-and-says-so.md).

## 1. Context

- ADR-0005 kept the SQLite memory store (`src/memory/`) off in production and made the app report that state. It
  had been off since 2026-04-24, because the infra compose file mounted `./sre-memory.db`, a path that never existed,
  so Docker created an empty root-owned directory in its place, and `MEMORY_DB_PATH` was never set.
- #75 asked whether to turn it on. With the store on, the agent gets its open incidents and recent query patterns in
  the system prompt, alert enrichment with incident history, metric baselines, and the weekly report's comparison
  with the previous report and its baseline refresh. `/mcp` and the agent also gain the four `memory_*` tools, one of
  which (`memory_record_incident`) writes.
- On 2026-12-05 the store was checked end to end on a throwaway database at `e541f79`: the gauge read 1, the four
  tools were listed on `/mcp`, an incident was recorded and found again, the agent answered from the open incident in
  its system prompt, and a weekly report saved itself along with 5 baselines.

## 2. Decision

The owner turned the memory store on, on 2026-12-05. The infra VM mounts a directory owned by uid 1001
(`/srv/infra/sre-memory`) at `/app/memory`, and sets `MEMORY_DB_PATH=/app/memory/memory.db` for sre-agent
(home-server#423). `log_memory_status()` and the `sre_assistant_memory_store_enabled` gauge from ADR-0005 stay as
they are: a store that fails to open is still an ERROR and a 0.

## 3. Consequences

1. `/mcp` lists four more tools, and `memory_record_incident` is the one tool on `/mcp` or in the agent that writes.
2. Incident records have no owner field. Every web UI account, and every `/mcp` client, sees every incident. That is
   fine for a single-owner instance. Accounts for other people would first need incidents scoped to an owner.
3. `memory_search_incidents` matches its `query` as one substring and has no status filter, so a question like
   "which incidents are open" is answered from the system prompt's open incidents, not from the tool (#90).
4. The public demo still refuses the four tools and runs with the store off (`src/agent/demo.py`).
5. The database is new on 2026-12-05. The weekly report's comparison with last week starts with the second report.
