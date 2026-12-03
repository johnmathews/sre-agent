# Public demo: identity, isolation and caps

The first part of the public demo (lane unit W12a): an anonymous demo session, the layers that keep it on
made-up data, and the daily caps. The fixture homelab, the web UI and the infra lines follow. Details:
[docs/demo.md](../docs/demo.md), [ADR-0009](../docs/adr/0009-the-public-demo-runs-in-the-production-instance.md).

## Decisions

- **The owner's four calls (2026-12-03):**
  - the demo runs in the production instance, not a separate one;
  - visitors start it without a login;
  - it uses `claude-sonnet-5-5` with 8 turns per question;
  - it allows 10 questions per address and 100 per day.

  I had recommended a separate instance and a published login. Both choices are recorded in ADR-0009.
- **Fail-closed layers instead of one switch:**
  - The demo agent is a separate object, with its own key, model and turn limit. Its CLI gets an empty config
    directory, so it has no production login to fall back on.
  - Its tool server's handlers always enter the demo context. That doesn't depend on how the SDK propagates
    context into in-process tool calls.
  - `get_settings()` switches to a demo view built from an allowlist.
  - An outbound guard on `httpx.Client.send` and `AsyncClient.send` refuses any host but the fixture server.

  Mutation checks remove each layer in turn, and each removal turns a test red.
- **Settings by allowlist.** `demo_view` names the handful of fields it keeps and sets the rest itself. A test sets
  every real string setting to a marker and checks that none reaches the view.
  `conversation_history_dir` was the one default that named a real place, and the test caught it.
- **Tools by name.** Every tool is either offered or refused with a reason, and each offered tool is run in demo
  mode against a mocked fixture host. Refused:
  - runbook search, which embeds through a third-party API;
  - memory, which is the owner's;
  - upgrade status, which is owner-only;
  - the conversation tools, which are MCP only;
  - TrueNAS for now, because its tools refuse non-https URLs before sending their key and the fixture server is
    plain http.
- **Caps before the model.** Questions are counted in the accounts store, per `CF-Connecting-IP` and in total,
  before any agent call. A missing or bad header counts as one shared address. The per-address count is only
  trustworthy while the web UI is reachable through cloudflared alone, which is an infra requirement for the
  compose file. The daily total and the key's own spend limit bound cost regardless.
- **No history.** A demo question gets a fresh session id and writes nothing. Follow-up questions in the demo do not
  see earlier ones for now.

## Gate round 1

The coordinator's review asked for three changes:
- **The CLI child's environment.** The SDK starts the claude CLI with the server's whole environment, overlaid by
  `options.env`, and cannot drop a variable. I read `subprocess_cli.py` to confirm that. The demo's child now gets:
  - every inherited variable blanked but a few harmless ones, again on every call;
  - no built-in tools and no settings sources;
  - an empty home and working directory.

  The test builds the SDK's own transport from the options of a real demo call and captures what
  `open_process` would be given. The per-call rebuild of the options also dropped fields it didn't copy; it now
  keeps `tools`, `setting_sources` and `cwd`.
- **Errors.** A demo visitor sees a fixed message when a question fails, never the exception text.
- **Redirects.** The guard moved from `send` to `_send_single_request`, which every hop goes through, so a
  redirect to another host is refused. Its error no longer names the refused host.

## Next

- W12b: the fixture server and its made-up homelab.
- W12c: the web UI's "Try the demo", the nginx allowlist entry for `/auth/demo`, and a CSP.
- W12d: the infra VM's settings, the fixture container and the cloudflared-only route, which go to lane edge.
