# ADR-0008: The public demo runs on made-up data

**Status:** Accepted. **Date:** 2026-12-03.

## 1. Context

- The web UI gets accounts and a login of its own, then a public demo account, so strangers can try the agent
  without the owner's Cloudflare Access login.
- The owner asked whether the demo could show the real homelab with its output redacted, or would need made-up
  data.
- A sample of every read-only tool's live output, redacted by rule, still carried personal and household data in
  five of nine tool groups: names inside device, share and SSH key labels, per-device traffic, login names, media
  titles, chat names, hardware serials and out-of-date image lists. Logs also carry text that outsiders write, which reaches the
  model as tool output. [public-demo-data.md](../public-demo-data.md) has the method, the results and the options.

## 2. Decision

The demo account's tools read made-up data only. A fixture backend answers the same HTTP calls the tools make to
Prometheus, Loki, Grafana, Proxmox, TrueNAS and PBS, with a coherent fictional homelab whose timestamps move to the
present. The fixtures build on the eval runner's mocked cases (`src/eval/runner.py`). The demo account never
reaches the real backends, the documentation MCP, other accounts' conversations, memory, `/report` or the Upgrade
Advisor. The owner chose this option on 2026-12-03.

## 3. Consequences

1. No real name, address, device or activity can reach a visitor, whatever a future tool or exporter adds, because
   the demo never calls a real backend.
2. Prompt injection through tool output needs a fixture the project wrote, so it is out of the demo's reach.
3. The fixtures are work to build and keep coherent: each tool the demo offers needs fixtures, and a new tool is
   unavailable to the demo until it has them.
4. The demo shows how the agent reasons and which tools it picks, not the owner's network.
5. Showing any real data to the demo account is a new decision, recorded in a new ADR that supersedes this one.
