# Sessions end 90 days after sign-in

A small follow-up to accounts and sign-in (lane unit W11c). The owner decided on 2026-12-03 that a web UI
session should end 90 days after sign-in, however often it is used. The 30-day sliding window stays.

## Decisions

- **The cap lives in the store.** `SESSION_MAX_AGE = timedelta(days=90)` in `src/auth/store.py`.
  `create_session` and the sliding refresh in `lookup_session` both set the expiry to the earlier of
  `now + AUTH_SESSION_DAYS` and sign-in + 90 days. The API only reads the result.
- **Fixed in code, not a setting.** The owner's decision was 90 days, and nothing else needs to change it. A
  setting can come later if one is needed.
- **Existing sessions count from their own sign-in.** Every session row already stores `created_at`
  (`NOT NULL` since the table was made), and `lookup_session` checks `created_at + 90 days` as well as the
  stored expiry. So a session from before this change ends 90 days after it began, with no migration.
- **The cookie follows the session.** A refresh near the cap re-sends the cookie with a `Max-Age` of the
  time left, not 30 days, so the browser drops it when the server does. At sign-in the cookie lasts the
  shorter of `AUTH_SESSION_DAYS` and 90 days.
- **The sweep drops capped sessions too.** Each sign-in deletes sessions whose expiry has passed or that
  began more than 90 days ago.

## Verified

- Tests first, 4 red before the change:
  - in the store: a session used every 20 days still ends at 90 days;
  - a TTL longer than the cap stops at it;
  - a session from before the cap ends 90 days after its sign-in;
  - through the API: the refreshed cookie at day 85 lasts about 5 days, and day 90 answers 401.
- Two mutations were each caught: with no cap on lookup, 1 test failed, and with no clamp on refresh, 2
  failed.
- `make check`: 2843 passed, coverage 94%.

## What is deliberately not done

- **No setting for the cap.** See above.
- **No message in the UI about the cap.** When it is reached, the next request gets 401 and the sign-in
  screen shows, the same as for any ended session.

## Also in this PR: the docs audit of the merged demo

`/done`'s docs audit of the merged demo (sre-agent#68), run by a separate reviewer against the shipped code, found
no wrong claim about limits, ports, settings, routes or the CSP. It found gaps, fixed here in docs only:

- `CLAUDE.md`'s Source Layout had no `src/auth/`, `src/demo_fixture/` or `demo/`;
- `web/CLAUDE.md` and `docs/web/architecture.md` left out the auth store (and its demo state), `SignIn` and
  `ErrorBubble`;
- `docs/auth.md`'s refusal table had no `demo`, `demo_unavailable` or `demo_cap` rows;
- `docs/demo.md` did not list the fixture's own environment variables;
- `readme.md` linked `docs/demo.md` only from its file tree, and the tree was out of order;
- the demo banner says "Up to 10 questions a day" in fixed text, while `DEMO_DAILY_PER_ADDRESS` can change. This
  is now noted in `docs/web/api-integration.md`. Making the banner read the setting is left as a follow-up.

`make check` passed after the docs changes, with 2843 tests.
