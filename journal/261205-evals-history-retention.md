# Conversation history: a retention setting and an off-loop listing

Conversation history had no retention, and `GET /conversations` and `/conversations/search` read every file on the
event loop (#41, part 1). Infra held 1092 files on 2026-12-04. Listing is still fast, but every file read stalled
every other request on the same loop.

## Decisions

- **The owner keeps every conversation.** Asked on 2026-12-05 with 90, 180 and 365 days on offer, the owner chose to
  keep them all. `CONVERSATION_RETENTION_DAYS` ships with a default of 0, which deletes nothing, so the owner can turn
  it on later without a code change.
- **Above 0, it deletes by last update:** once at startup, then once a day, with a log line giving the count. A file it
  cannot read or date is kept: retention never deletes what it cannot date.
- **The two full scans run in a worker thread** (`asyncio.to_thread`): list and search. Get, rename and delete touch
  one file and stay as they are. The MCP list tool is sync, and `run_tool` already runs sync tools in a thread.
- **No index file.** A thread keeps the loop free at today's size without a second source of truth to keep in step.

## Verified

- Tests first: seven failed before the change, for the right reasons (`the scan ran on the event loop`, the missing
  `prune_conversations`, an old file surviving startup).
- Mutation: calling `list_conversations` on the loop again fails the off-loop test.
- `tests/test_history.py`, `tests/test_conversation_ownership_integration.py`, the API, MCP identity and web contract
  tests: all passed. `make lint` and `make typecheck` clean.
