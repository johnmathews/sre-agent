# Demo banner states the server's daily limit

The demo banner said "Up to 10 questions a day" in fixed text, while the real limit is the server setting
`DEMO_DAILY_PER_ADDRESS` (#69). A change to the setting would have left the banner wrong. Unit W12 of the issue sweep
(run manual-20261204T230120Z, lane runbooks).

## Decisions

- **`GET /auth/demo` carries the limit.** `DemoAvailability` gains `daily_questions`: the setting while the demo is
  on, `null` while it is off, so a disabled demo exposes none of its config. The field is required and nullable, so
  the UI type is `number | null` and `tests/test_web_contract.py` keeps both sides in step.
- **The store asks once it knows the visitor is a demo one.** Before, `GET /auth/demo` ran only on the sign-in
  screen. `check()` now calls it too when `/auth/me` answers `demo: true`, so a reload in a demo still gets the
  number.
- **No number beats a wrong one.** While the call has not answered, or when it fails, the banner leaves out the
  "Up to N questions a day." sentence and keeps the rest of the owner's wording. A limit of 1 reads "question".
- **The spec serves the limit itself.** `demo.spec.ts` registers its own `GET /auth/demo` route after `mockBackend`
  (later routes answer first), so the shared `fixtures.ts` stays as it was.

## Verified

- New server assertions failed before the change and pass after (`tests/test_demo_api_integration.py`,
  `tests/test_web_contract.py`: 32 passed).
- The two new Playwright specs failed against the fixed "10" and pass after; `demo.spec.ts` on mobile-safari: 9
  passed.
- `make lint`, `make typecheck`, `npm run typecheck`, `npm run lint`: clean. The full suites run once per batch.
