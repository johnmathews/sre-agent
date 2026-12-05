# The `/mcp` access check runs `enforce` in production

> Purpose: record that production switched `MCP_ACCESS_MODE` from `log` to `enforce` on 2026-12-05, and why. The
> switch is home-server#551 (closes home-server#422); this repo only corrects the docs that described `log`.

## 1. What changed

- **Production:** `McpAccessCheck` now answers `403` to a `/mcp` request without a valid Access JWT for the MCP
  application's AUD. Cloudflare Access and cloudflared already refused those requests on the tunnel, so the change
  closes the remaining path, a direct call to the container port on the infra VM.
- **Docs:** `docs/architecture.md` ("Access check") and `docs/tool-reference.md` now say production runs `enforce`.
  ADR-0002 stays as written: it is a point-in-time record, and this was the step it planned.

## 2. Why it was safe to switch

Over the seven days to 2026-12-05 every real client arrived `verified`: Gatus, Claude Code, and the claude.ai
connector, which signs in through Access's managed OAuth (#92) and is named `john`. The one `missing` request came
from the web UI container's address on 2026-12-02, and the web UI does not use `/mcp`. John chose to switch without
waiting out a fresh seven days.

## 3. Undo

Set the mode back to `log` in home-server and redeploy sre-agent's config (`docs/mcp-clients.md` §5.3).
