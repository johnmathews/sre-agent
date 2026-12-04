# runbook_search: failures are errors, and the description lists what is indexed

`runbook_search` caught every vector-store failure and returned it as plain text, so a `/mcp` client got no `isError`
and the call counted as a success (#52, first item). It also answered "No relevant runbook content found" for an
empty index and for a query with no match alike. Its description named 12 hand-written topics while `runbooks/` held
20 (#60).

## Decisions

- **Raise `ToolException` on every failure.** The registry's `run_tool` lets it through, so `/mcp` returns an error
  result. `handle_tool_error = True`, as on the other tools, gives the chat agent the same message as text.
- **Three failure messages.** A missing collection says the index is not built yet; an empty one says it is empty;
  anything else names the exception. With no relevance threshold Chroma returns the top k from any populated
  collection, so an empty result is checked with `store.get(limit=1)` before it is called "no match".
- **The description comes from the source files, not the store.** `/mcp` registers its tools before the startup check
  builds an absent index, so the store can be empty when the description is read. The check loop rebuilds the index
  whenever those files change, so the files are what the index holds once it is in sync. The list reads
  `source_dirs()` (`runbooks/` and each `EXTRA_DOCS_DIRS` entry) with the loader's title rule (first H1, else file
  name), so it keeps working when the runbooks move to the private repo (#39). No folder name is hardcoded.
- **Hand-written hints dropped.** The old text carried facts such as "quiet hours (currently disabled)" and the ZFS
  pool names. Those belong in the runbooks, where they are searched, not in a description that goes stale.
- **The rebuild hint names the runbook by title**, not by its `runbooks/` path, which goes away with #39.

## Verified

- New tests in `tests/test_runbook_search.py` failed first (import error on `tool_description`), then passed: 15.
- Mutations: dropping the empty-index branch fails `test_empty_index_raises_tool_exception`; dropping
  `handle_tool_error` fails `test_agent_surface_gets_the_message_as_text`.
- `test_index.py`, `test_agent.py`, `test_mcp_server_integration.py`, `test_tool_registry.py`, `test_mcp_tools.py`,
  `test_demo_isolation.py`: all pass. `make lint` and `make typecheck` clean. The full suite runs in the batch.
