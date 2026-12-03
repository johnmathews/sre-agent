# ADR-0009: The public demo runs in the production instance, without a login

**Status:** Accepted. **Date:** 2026-12-03.

## 1. Context

- [ADR-0008](0008-the-public-demo-runs-on-made-up-data.md) decided that the demo's tools read made-up data only.
  It left open where the demo runs and how visitors get in.
- A separate instance would hold no real credential at all, so no code path could reach real data. It costs two
  more containers and a host of its own.
- A demo identity in the production instance shares the process that holds the real backends' URLs and tokens.
  It then rests on code to keep the demo on made-up data.
- A published demo login keeps the login form, its lockout and one account to disable. No login lets a visitor
  start at once, leaving the daily caps as the only limit.

## 2. Decision

The demo runs in the production instance, and visitors start it without a login (`POST /auth/demo`). It uses
`claude-sonnet-5-5` on its own spend-limited key, at most 8 agent turns per question, 10 questions per client
address per day and 100 per day in total. The owner chose all four on 2026-12-03, against the recommendation of a
separate instance and a published login. ADR-0008's rule stands: the demo reads made-up data only.

## 3. Consequences

1. Keeping the demo on made-up data is the job of code, in layers that each fail closed ([demo.md](../demo.md)):
   - The demo agent has its own tool server, key, model and empty CLI config directory.
   - Inside a demo request, `get_settings` returns settings built from an allowlist.
   - An outbound guard refuses any HTTP request from a demo request to a host other than the fixture server.
   - Tests exercise every tool in demo mode, and a new tool fails them until it is classified.
2. A tool that reaches out by anything but HTTP, or holds the owner's data, is never offered to the demo.
3. Without a login, the per-address cap trusts `CF-Connecting-IP`. That holds only while the web UI can be
   reached through cloudflared alone. The daily total bounds spend whatever any header says, and so does the key's
   own spend limit.
4. Turning the demo off is one setting (`DEMO_ENABLED=false`), which also ends every demo session.
5. Moving the demo to a separate instance later needs no change to ADR-0008, only a new ADR superseding this one.
