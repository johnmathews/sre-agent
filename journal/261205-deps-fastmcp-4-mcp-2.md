# fastmcp 4 with mcp 2

> Purpose: record the fastmcp 3 → 4 and mcp 1 → 2 move (#37, part 2), what broke, and how `/mcp` was checked.

## 1. What changed

- `pyproject.toml`: `fastmcp>=4.2.7,<5` (was `>=3.4.10,<4`); the uv constraint on `mcp` is `>=2.3,<3` (was
  `>=1.30,<2`). Lock: fastmcp and fastmcp-slim 4.2.7, mcp 2.3.0, new `mcp-types` 2.3.0. authlib, httpx-sse, keyring
  and its jaraco/secretstorage helpers drop out.
- `src/api/mcp_server.py`: `ToolAnnotations` takes mcp 2's snake_case keywords (`read_only_hint`,
  `open_world_hint`, `destructive_hint`, `idempotent_hint`). mypy caught all six.
- No change in `src/api/mcp_access.py` (W6's file).

## 2. What changes on the wire: one optional field

fastmcp 4 gives every tool a `title` in `tools/list`. `Tool.to_mcp_tool` (`fastmcp/tools/base.py`) falls back to a
title made from the name, such as "Get Current Time", when the tool sets none; fastmcp 3 left the field out. MCP marks
`title` optional and clients that do not know it ignore it, so nothing breaks. `_contract` now records `title`, and
the snapshot was regenerated. Comparing it with the old one, every one of the 37 tools gains a title and nothing else
moves. Names, parameters, defaults, limits and annotations are as before. The gate found the field; the first
version of this entry said the wire was unchanged.

## 3. What broke, and only in tests

- **Field names.** mcp 2 renames the Python fields to snake_case and keeps camelCase as the JSON aliases, so the
  wire names are unchanged. Reading the old names still works through a fastmcp shim that warns. The tests now read
  the new names and pass with `-W error::DeprecationWarning`.
- **The contract snapshot.** `_contract` dumped annotations with `model_dump()`, which gives Python names. In mcp 1
  those happened to be camelCase, in mcp 2 they are not. It now dumps `by_alias=True`, so it records the wire names,
  and the annotations in `tests/snapshots/mcp_tools_contract.json` stay as they were. The only change to the file is
  the `title` field from section 2.
- **The SDK server tests.** `tests/test_mcp_tools.py` and `tests/test_tool_registry.py` called the low-level
  server's `request_handlers` dict, which mcp 2 removed. They now talk to it through `mcp.Client(server)`, a real
  in-process MCP session. claude-agent-sdk 0.2.189 supports both mcp majors (`claude_agent_sdk/_internal/_mcp_compat.py`),
  so production's agent path needed no change.

## 4. Checked

- `make lint`, `make typecheck`; the `/mcp`, SDK-server, registry, access, identity, tool-call, API and web-contract
  test files pass with deprecation warnings as errors (208 tests after rebasing onto batch 2, 1732b7f).
- `make smoke`, re-run on this commit directly on 1732b7f, so with W6's `/mcp` access changes: image built;
  `/health`, `/mcp` `initialize` and `tools/list` (15 tools) and the bundled CLI pass.
- Two independent clients against that image over Streamable HTTP:
  - an mcp 1.30 Python client: protocol 2025-11-25, 15 tools, all with `readOnlyHint`, and `get_current_time`
    called;
  - the TypeScript SDK through `@modelcontextprotocol/inspector` 2.17.0 `--cli`: 15 tools, `readOnlyHint` on all.
- Not checked: the deployed server through Cloudflare Access with the claude.ai connector. That needs the merge and
  WUD's redeploy; the check after deploy is `sre_agent_list_conversations` or any tool through the connector.
