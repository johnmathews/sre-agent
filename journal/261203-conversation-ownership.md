# Conversation ownership

Each conversation now belongs to the web UI account that started it. This completes the accounts work in
[261203-accounts-and-sign-in.md](261203-accounts-and-sign-in.md): before it, any signed-in account could
read, rename, delete and continue every conversation. Details: [docs/conversation-history.md](../docs/conversation-history.md),
"Ownership".

## Decisions

- **Owner by username, in the conversation file.** The history stays one JSON file per conversation with an `owner`
  field. A username, not the account id, because the accounts store and the history live on separate mounts: a
  restored or rebuilt accounts store keeps its usernames but may not keep its ids. There is no rename command, so a
  username is stable.
- **The agent code does not change.** The routes run the agent inside `owned_by(username)`, a context variable like
  the per-request timezone, and `save_turn` / `load_turns` read it. Passing an owner through both agent paths
  (four `save_turn` calls, two loads) would have touched far more code for the same result.
- **Refuse, before the agent runs.** `/ask` and `/ask/stream` answer 404 for a `session_id` the account does not own.
  The history layer refuses too (no append, no load), in case two accounts start the same new `session_id` at once.
- **Old conversations are nobody's until claimed.** Files from before accounts have no owner. The web UI shows them
  to no one until `python -m src.auth claim-conversations <username>` gives them to an account; an automatic claim
  would have to guess which account is the owner's.
- **No owner refuses; the operator's view is explicit.** Every reader takes a required `owner`: a username or
  `ALL_OWNERS`. With no owner set, `save_turn` and `load_turns` refuse with an ERROR, so a future web path that
  forgets `owned_by` fails closed. The MCP conversation tools and the CLI pass `ALL_OWNERS`; the tools are the
  operator's, behind Cloudflare Access. (Gate round 1 found that "no owner" first meant "every file".)
- **The checkpointer thread is per account.** LangGraph's in-memory checkpointer was keyed by session id alone, so an
  id one account deleted and another reused would resume the first one's messages. `thread_key` adds the owner.
- **Lookups match the id exactly.** `_find_existing_file` used `*_{id}.json`, which let `b` match `..._a_b.json`.
- **The UI reloads** on sign-out and when a different account signs in, so the last account's chat and list cannot
  stay in memory.

## Not done here

`/report` is still open to every signed-in account; keeping the demo account off it is part of the demo account
unit.

## Before this ships

After the accounts store is live and the first account exists, run `claim-conversations` for that account, or the
existing history disappears from the web UI (it stays on disk and on `/mcp`).
