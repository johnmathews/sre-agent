# Accounts and sign-in

The web UI's routes need a signed-in account. This page covers how accounts, sessions and the login
lockout work, how to configure them, and how to manage accounts.

## What needs a session

| Needs a session | Open | Own check |
|---|---|---|
| `/ask`, `/ask/stream`, `/conversations*`, `/report`, `GET /auth/me` (a demo visitor may use the first two and the last, see "The public demo") | `/health`, `/metrics`, `POST /auth/login`, `POST /auth/logout`, `GET` and `POST /auth/demo` (the public demo), the docs routes (404 unless `API_DOCS_ENABLED`) | `/mcp` (Cloudflare Access JWT, `docs/mcp-clients.md`), `/upgrades/batches/*` (Access JWT + approver list + single-use token), `/incidents/gatus` (bearer token) |

`tests/test_auth_api_integration.py::test_every_route_needs_a_session_or_is_listed_public` walks every
entry of `app.routes`, included routers too. FastAPI routes must take the `CurrentAccount` dependency or be
in `PUBLIC_ROUTES` with a reason; anything else (a mount, a websocket, a plain Starlette route) must be in
`OTHER_ROUTES` with what guards it, which today holds only the `/mcp` mount. A new route of any kind
fails that test until it does one or the other.

Refusals carry `detail.reason` (`AuthErrorReason` in `src/api/auth.py`):

| Status | Reason | When |
|---|---|---|
| 503 | `auth_unavailable` | `AUTH_DB_PATH` is unset or the store does not open. The server logs why at startup. |
| 401 | `auth` | No session cookie, or the session expired, was ended, or its account is disabled |
| 403 | `origin` | A POST, PATCH or DELETE whose `Origin` is not in `AUTH_PUBLIC_ORIGINS` |
| 401 | `invalid` | Login: wrong username or password (the same answer for both) |
| 423 | `locked` | Login: too many failures; `retry_after` and the `Retry-After` header give the seconds |
| 503 | `busy` | Login: the password hasher's queue is full; retry after 1 second |
| 403 | `demo` | A demo visitor on a route the demo does not offer |
| 404 | `demo_unavailable` | `POST /auth/demo` while the demo is off |
| 503 | `demo_unavailable` | `/ask` or `/ask/stream` for a demo visitor when the demo agent is not running |
| 429 | `demo_cap` | The day's demo questions (per address or in total) or demo sessions (per address) are used up |

## Conversations

Each conversation belongs to the account that started it: the web UI lists, searches, opens, renames and deletes only
that account's conversations, and `/ask` and `/ask/stream` answer 404 for another account's `session_id`. Conversations
saved before accounts have no owner and are shown to nobody until `python -m src.auth claim-conversations <username>`
gives them to an account. Details: [conversation-history.md](conversation-history.md), "Ownership".

`/report` is not scoped: any signed-in account can run it.

## The public demo

`POST /auth/demo` starts an anonymous demo session when `DEMO_ENABLED` is on, and `GET /auth/demo` says
whether it is, with the daily question limit. A demo visitor may use `/ask`,
`/ask/stream` and `/auth/me`; every other route here answers 403 `demo`. Demo answers come from a made-up
homelab, with daily caps. Details: [demo.md](demo.md).

## Configuration

| Setting | Default | Meaning |
|---|---|---|
| `AUTH_DB_PATH` | empty | SQLite file for accounts, sessions and the lockout counters. Empty: the routes above answer 503 (fail closed). |
| `AUTH_PUBLIC_ORIGINS` | empty | Comma-separated origins (`https://host[:port]`) the browser signs in from. Empty: every login and write gets 403. |
| `AUTH_COOKIE_SECURE` | `true` | Secure cookies with the `__Host-` prefix. Set `false` only for plain-http local use. |
| `AUTH_SESSION_DAYS` | `30` | Session length; it slides forward on use, up to 90 days after sign-in. |
| `API_DOCS_ENABLED` | `false` | Serve `/docs`, `/redoc` and `/openapi.json`. |

In Docker the store lives on its own bind mount, `${AUTH_HOST_DIR:-./auth}:/app/auth`, with
`AUTH_DB_PATH=/app/auth/auth.db`. The container runs as uid 1001, so the host directory must be
owned by `1001:1001`, or the store does not open and the routes answer 503. The server creates the
file with mode 0600, and SQLite gives its `-wal` and `-shm` files the same mode.

## Sessions

- Login returns two cookies: `__Host-sre_session` (the session; HttpOnly, Secure, SameSite=Lax,
  Path=/) and `__Host-sre_device` (this browser's login device; HttpOnly, Secure, SameSite=Strict,
  one year). Without `AUTH_COOKIE_SECURE` the names drop the `__Host-` prefix.
- The cookie values are random 32-byte tokens. The store keeps only their SHA-256, so a copy of the
  database cannot be replayed as a login.
- A session lasts `AUTH_SESSION_DAYS`. A request more than a day after the last refresh moves the
  expiry to `AUTH_SESSION_DAYS` from now and re-sends the cookie.
- However often it is used, a session ends 90 days after sign-in (`SESSION_MAX_AGE` in
  `src/auth/store.py`). The sliding refresh never moves the expiry past that, and near the end the
  re-sent cookie lasts only until it. Then the user signs in again. The cap counts from each
  session's stored sign-in time, so sessions started before the cap existed end 90 days after their
  own sign-in too.
- A password change or a disabled account ends that account's sessions immediately. Sign-out ends
  the current session.
- Passwords are hashed with argon2id (`argon2-cffi` defaults). A login with a hash made under older
  parameters stores a new hash. One hash runs at a time; up to 8 more wait up to 5 seconds, and any
  beyond that get `busy`. An unknown or disabled username still costs one hash, so the response time
  does not say which usernames exist.

## Login lockout

Five failed logins within 15 minutes lock that key for 15 minutes (423). The key depends on the
browser:

- **A known browser**: one that has signed in to this account before and still holds its
  `__Host-sre_device` cookie. It has its own counter, `device:<account>:<cookie hash>`.
- **Every other client**: they share one counter per username, `user:<username>`.

The trade-off: **a stranger who guesses passwords can lock the owner out of new browsers for 15
minutes at a time, but never out of a browser the owner has already signed in from.** The
stranger's failures land on the shared `user:` counter, and the owner's known browser counts on its
own key. A stranger who copies the device cookie needs the browser's cookie jar, which is a bigger
problem than a lockout. Tests: `test_a_stranger_cannot_lock_the_owner_out_of_a_known_browser`
(`tests/test_auth_login.py`) and
`test_a_stranger_locks_new_browsers_but_not_the_owners_known_one`
(`tests/test_auth_api_integration.py`).

A successful login clears its key's counter.

The store stays small under a flood of guesses:

- A username that no account could have (outside the rules in "Managing accounts") gets the wrong-password
  answer after the same hashing cost, and nothing is written.
- Each failure first deletes counters whose window has passed and that are not locked, so made-up but
  well-formed usernames leave at most one window's worth of rows.
- Each successful login forgets login devices not seen for a year, the device cookie's lifetime.

## Writes need the right Origin

SameSite=Lax keeps the session cookie off cross-site requests, but a sibling host on the same site
could still send a write with it. So every request that is not GET, HEAD or OPTIONS must carry an
`Origin` header listed in `AUTH_PUBLIC_ORIGINS`, login and logout included. Browsers send `Origin`
on these requests on their own.

## Managing accounts

There is no sign-up. Accounts are made with the CLI, inside the container:

```sh
docker exec -it sre-agent python -m src.auth add <username>      # asks for the password twice
docker exec -it sre-agent python -m src.auth passwd <username>   # new password; ends its sessions
docker exec -it sre-agent python -m src.auth disable <username>  # ends its sessions
docker exec -it sre-agent python -m src.auth enable <username>
docker exec -it sre-agent python -m src.auth list
docker exec -it sre-agent python -m src.auth claim-conversations <username>  # conversations from before accounts
```

The store is `--db`, else `AUTH_DB_PATH`. `add` and `passwd` take `--password-stdin` for one line
on stdin. Usernames are 1 to 64 ASCII letters, digits, `.`, `_`, `@` or `-`, and are matched without
regard to case. Passwords need at least 12 characters.

## Source

- `src/auth/store.py`: the SQLite schema and queries
- `src/auth/login.py`: the hasher queue, the lockout and the login steps
- `src/auth/__main__.py`: the CLI
- `src/api/auth.py`: the routes, the `require_account` dependency and the Origin check
- `web/src/stores/auth.ts`, `web/src/components/SignIn.vue`: the UI side
  ([docs/web/api-integration.md](web/api-integration.md), "Sign-in")
