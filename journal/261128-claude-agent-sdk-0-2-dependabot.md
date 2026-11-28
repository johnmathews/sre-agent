# claude-agent-sdk 0.2 and the open Dependabot alerts

2026-11-28. Fixes #36.

## 1. What was open

Six Dependabot alerts:

- **claude-agent-sdk** (#77, #112, critical): GHSA-h4mw-j7qp-8mwm. Before 0.2.121 the SDK passed `resume` to the CLI
  unvalidated, so a dash-prefixed value became a CLI flag (`--mcp-config`, then arbitrary command execution). This
  code never passes `resume`, so it was never reachable. The fix sat above the `<0.2` cap.
- **chromadb** (#20, #52, #53, #54): four advisories in Chroma's HTTP server: two remote-code paths through
  `trust_remote_code` on the collections API, and two tenant-authorisation gaps. No release fixes them: 1.5.9, the
  newest on PyPI, is still in every advisory's range.

## 2. Decisions

- **SDK: `>=0.2.121,<0.3`, locked 0.2.189** (bundled CLI 2.1.85 → 2.1.332). The changelog from 0.1.51 to 0.2.189 has
  one breaking change, `skills` name validation, and this code does not set `skills`. No code change was needed.
- **`CLAUDE_CODE_STREAM_CLOSE_TIMEOUT` stays.** The 0.2.127 fix should make it redundant. Removing it is a separate
  change, made only after long multi-tool loops have run in production on the new SDK. Keeping it costs nothing.
- **chromadb is not upgraded.** No fixed release exists, and the store is opened only in-process with
  `chromadb.PersistentClient`, with no Chroma server, so the vulnerable endpoints do not exist here. Moving 1.5.0 →
  1.5.9 buys no security and risks the store format, so it waits for a fixed release.
- **No general lock refresh.** `uv lock --upgrade --dry-run` moves ~60 packages. That is a different change.

## 3. Verification

- `make check`: ruff, mypy strict, 2499 passed, coverage above the floor.
- `make smoke`: image builds, `/health`, `/mcp` initialize + tools/list, bundled CLI `2.1.332 (Claude Code)`.
- Live SDK call from the worktree (`stream_sdk_agent`, model `claude-opus-4-6`): the agent called
  `prometheus_instant_query` through the in-process `sre` server and answered (47 targets up). That ran on the Mac's
  Keychain OAuth login. Production's file-based `.credentials.json` path is first exercised by the deploy.
- `pip-audit` after the lock change: 5 advisories, all chromadb, none fixable.

The local `.env` still names `claude-sonnet-4-20250514`, which the API now rejects ("issue with the selected model").
Production sets `claude-opus-4-6` through Ansible, so only local runs are affected.
