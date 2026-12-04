# A read-only `what_changed` tool

"What changed?" needed three tools and a mental merge: `upgrade_status` for deploys, `proxmox_list_tasks` for PVE
tasks, and `loki_correlate_changes` for container restarts. `what_changed(since, host?)` (#41, part 2) answers it in
one call, as one timeline, on `/mcp` and on both agent paths.

## Decisions

- **Container lifecycle only from Loki, no error lines.** Errors are symptoms, not changes, and
  `loki_correlate_changes` already covers them around a moment. The tool reuses Loki's `docker-events` query and
  parser by import, so both tools agree on what a lifecycle event is.
- **At most 7 days back, ending now.** It bounds the Loki and PVE reads (500 lines or tasks each, with a note when the
  cap is reached) and the output (the newest 150 changes).
- **`host` filters what records a host.** Loki by its `hostname` label. Proxmox tasks by guest name through `host_key`,
  and the node's own tasks when `host` names the node. Deploys record only a container, so they are never filtered and
  the header says so. When the guest lists fail and `host` is set, the Proxmox source is `unavailable`, never an
  empty list that reads as "nothing changed".
- **Enabled when any source is configured**, group `changes`. A source that is not configured or fails is one header
  line, and the call fails only when every configured source does.
- **Refused in the demo.** It reads the advisor's local database, which stays owner-only.
- **The agent's system prompt names it**, so "what changed since…" stops going to `loki_correlate_changes`.

## Verified

- `tests/test_what_changed.py`: 20 tests with a real advisor SQLite file, Proxmox and Loki mocked by respx. The code
  came before these tests. Two mutations prove they bite: dropping the sort fails one test, dropping the host filter
  fails two.
- Registry, demo isolation, docs-reference, MCP contract (snapshot regenerated), SDK agent and upgrade_status tests:
  306 passed. `make lint` and `make typecheck` clean. No live call against Proxmox or Loki: that needs the owner's go.
