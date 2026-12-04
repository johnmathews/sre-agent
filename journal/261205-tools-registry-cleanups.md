# Registry clean-ups: a dead function, two dead branches and a field named for the wrong window

Three leftovers from the move to one tool registry (#53). None was wrong at runtime; each misled a reader.

## Changes

- **`get_memory_tools()` deleted** from `src/memory/tools.py`, with its now unused `BaseTool` import. `TOOL_SPECS`
  registers the memory tools; nothing called it. `docs/architecture.md`'s layout line now says so.
- **`_summarize_tool_input` reads only `query`, `search_term` and `vmid`.** The `pattern` and `uid` branches matched
  no registered tool's arguments. This is the one function lane tools edits in `src/agent/agent.py` (a named seam).
  A new test checks that every argument the summary reads belongs to some tool in `TOOL_SPECS`, so a branch for a
  removed argument fails a test instead of lingering.
- **`restarts_24h` is now `restarts_in_window`**, on `ContainerRecord` and as the query key. `service_health` sets
  that window to its own, so "24h" was wrong there. The source label, which `service_health` prints when the query
  fails, reads "restarts in the window". `container_status`'s own text keeps "in 24h", because it always counts 24h.

## Verified

- The updated tests failed first: 6 on the rename, 1 on the dead branches. Then the touched files passed: 191 in the
  agent, container, service health and tool-reference tests, 56 in the memory tests. `make lint` and
  `make typecheck` clean. The full suite runs in the batch.
