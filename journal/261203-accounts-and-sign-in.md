# Accounts and sign-in for the web UI

The web UI's routes (`/ask*`, `/conversations*`, `/report`) now need a signed-in account. This is
the first half of the work to give each person their own conversations; binding conversations to an
account comes next. Details: [docs/auth.md](../docs/auth.md).

## Decisions

- **Own SQLite store on its own mount** (`AUTH_DB_PATH`, `/app/auth`), separate from the memory and
  incident stores, so accounts can be backed up and restored on their own.
- **30-day sliding sessions.** The cookie holds a random token; the store keeps its SHA-256.
- **Fail closed.** Without `AUTH_DB_PATH` the protected routes answer 503 and the startup log says
  why. A deploy that forgets the setting locks the UI rather than opening it.
- **Per-browser lockout.** A browser that has signed in before keeps a device cookie and its own
  failure counter; everyone else shares one counter per username. A stranger can lock the owner out
  of new browsers for 15 minutes at a time, never out of a known one. The other option, one counter
  per username, lets a stranger lock the owner out everywhere.
- **Origin check on writes**, because SameSite=Lax still lets sibling hosts on the same site send
  them.
- **No sign-up.** Accounts come from `python -m src.auth` inside the container.
- **FastAPI's docs routes off by default** (`API_DOCS_ENABLED`). They are always registered and
  answer 404 when off, so enabling them in one test run cannot leak into the next.
- **A route census test** fails when a new route neither takes the session dependency nor is listed
  as open with its reason.

## UI

A sign-in form replaces the app while signed out, built from the app's existing controls. The
sidebar's last row shows the account and Sign out. Any 401 with reason `auth` returns to the form.
The nginx allowlist gained `/api/auth/(login|logout|me)`. The sidebar now pads its top and bottom
by the iPhone safe-area insets, since its new last row sits at the bottom of the screen.

## Gate round 1

The gate review asked for two fixes. The route census looked only at FastAPI routes, so a mount, a websocket or a
plain Starlette route could have opened an endpoint without failing it. It now walks every entry and
lists the `/mcp` mount with its guard. Login also wrote a failure counter for any username string, so a
script could grow the store without bound. Login now refuses impossible usernames before any write,
sweeps spent counters on each failure and forgets devices unseen for a year. The store file is created
0600.

## Found on the way

`tests/test_web_nginx.py` checked every server route against the allowlist, but routes added with
`include_router` arrive as a wrapper with no path, so `/upgrades/*` had not been checked. The test now
walks into the wrapper.

## Before this ships

The production compose and env need the `/app/auth` mount, `AUTH_DB_PATH` and
`AUTH_PUBLIC_ORIGINS` live before the merge, or the UI answers 503 after WUD redeploys. Then the
owner creates the first account.
