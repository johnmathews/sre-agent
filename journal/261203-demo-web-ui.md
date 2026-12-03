# The public demo in the web UI

The third part of the public demo (lane unit W12c): how a visitor starts it from the web UI, what the UI shows
them, the nginx path, and a Content-Security-Policy. Details: [docs/web/api-integration.md](../docs/web/api-integration.md),
"The public demo", and [docs/web/deployment.md](../docs/web/deployment.md), "Content-Security-Policy".

## Decisions

- **The owner picked the layout from a mockup (2026-12-03).** Three ways to offer the demo on the sign-in screen
  and two ways to say "this is the demo" inside it, drawn in the app's own Tailwind classes. The owner chose:
  - "Try the demo" under an "or" in the same card as the sign-in form, with one line saying it is a made-up
    homelab and needs no account;
  - a blue banner over the chat, which also shows on phones, where the sidebar is hidden.
- **`GET /auth/demo` says whether the demo is on.** Without it the UI would offer a button that answers 404 on
  every server that doesn't run the demo, the owner's own included. It needs no session, starts none and reads
  only `DEMO_ENABLED`. A failed call hides the button, so sign-in still works.
- **Starting the demo reloads the page.** The same rule as switching accounts: nothing of an earlier account's
  chat or list may stay in memory.
- **The demo UI makes no call the server would refuse.** The conversation list, search, session id and health
  panel are hidden, and the list refresh after an answer is skipped. The Playwright mock answers those paths with
  403 `demo` and records them, and the specs check the record stays empty.
- **The demo cap gets its own words.** A 429 `demo_cap` on a question now carries its reason to the error bubble,
  which says "The demo is done for today" instead of "Rate limited".
- **The CSP is strict, with no `unsafe-` source.** The built app needed no inline script or style. `img-src
  'self' data:` is the point: model answers are markdown, and a remote image in one would tell a third party
  the page was read. nginx drops server-level headers in any location with its own `add_header`. So the policy is
  set in both UI locations, and a test keeps the two the same. The proxied `/api/` paths keep the server's own
  headers, so the Upgrade Advisor's approval pages are unchanged.

## Verified

- Tests first:
  - the server tests (`GET /auth/demo`, the route census, the nginx allowlist and the CSP), 8 red, then green;
  - the contract test for `DemoAvailability`, red, then green;
  - `web/tests/e2e/demo.spec.ts`, 24 of 28 red. The 4 that passed are "demo off", which needs no code.
- `make check`: 2839 passed. The full Playwright suite: 270 passed.
- The built `sre-webapp` image, run locally: nginx sends the policy. In Chromium, with the API mocked in the
  browser, the demo answer that carried a remote image produced one violation, that image, blocked. Nothing else
  was refused, and the styles load. Screenshots of the sign-in card at phone width and the demo chat matched the
  mockup.
