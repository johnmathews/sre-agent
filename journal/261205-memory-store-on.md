# The memory store is on (#75)

John decided on 2026-12-05 to turn on the memory store, which had been off in production since April (ADR-0005).
[ADR-0010](../docs/adr/0010-the-memory-store-is-on.md) supersedes ADR-0005.

## Checks before the switch

On a throwaway database at `e541f79`:

- Free: `log_memory_status()` set the gauge to 1. The four `memory_*` tools were in `enabled_specs` for `mcp` and
  `agent`, and in an in-process `/mcp` `tools/list`. `memory_record_incident` wrote incident #1, and
  `memory_search_incidents` found it again.
- Paid, with John's go: the SDK system prompt included the open incident, and the agent named it in its answer.
  `generate_report()` ran in 18 s against live infra and saved one report and 5 metric baselines.

## The infra change

home-server#548 (closing home-server#423) mounts `/srv/infra/sre-memory` (uid 1001, 0750) at `/app/memory` and sets
`MEMORY_DB_PATH=/app/memory/memory.db` on sre-agent. The old mount, `./sre-memory.db`, had never existed as a file,
so Docker made it an empty root-owned directory, which the role now removes. It went live with `make infra t=sre` at
12:51 CET. The startup log read `Memory store enabled: /app/memory/memory.db`, Prometheus read
`sre_assistant_memory_store_enabled` 1, the live server listed 37 tools including the four memory tools, and
`/health` was healthy.

## Follow-ups

- `memory_search_incidents` matches `query` as one substring and has no status filter. In the paid check, the agent's
  own search for open incidents came back empty, though the system prompt had the incident. Filed as #90.
- Incident records have no owner. Every account and every `/mcp` client sees every incident (ADR-0010).
- The weekly report's comparison with last week starts with the second report on the new database.
