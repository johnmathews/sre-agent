# TrueNAS tools move from REST to JSON-RPC over wss

> Purpose: why and how the TrueNAS tools left the REST API (#38), the decisions on the way, what was verified, and
> what is still open. Unit W1 of engineering-team run manual-20261204T230120Z.

## 1. Why

TrueNAS deprecated its REST API in 25.04, the version running here (25.04.2.6), and removes it in 27. Every TrueNAS
tool used REST, and so did `hdd_power_status` and the `/health` ping, so the TrueNAS upgrade would have broken all of
them at once.

## 2. What changed

- `src/agent/tools/truenas_rpc.py`: a small JSON-RPC 2.0 client over `wss://<host>/api/current`. One session is one
  connection and one `auth.login_ex` login (`API_KEY_PLAIN`). A reader task matches responses to requests by id, so
  calls on a session run concurrently (at most 8 in flight; middleware refuses past 10).
- The five `truenas_*` tools call the methods REST mapped onto (`pool.query`, `sharing.nfs.query`, `smb.status`,
  `system.info`, `app.query` and the rest) over one session each. The formatters did not change, so the answers keep
  their text.
- `hdd_power_status` calls `disk.query` and `pool.query`; `/health` logs in and calls `core.ping`.
- `src/agent/tools/truenas_fake.py`: a fake JSON-RPC server for tests, since respx cannot see a websocket. An
  autouse fixture in `tests/conftest.py` points every non-e2e test at a fake that refuses connections, so no test can
  reach a real TrueNAS.
- New setting `TRUENAS_USERNAME`. `websockets>=16,<17` is now declared; it was already locked at 16.0 through
  uvicorn, fastmcp and langsmith.

## 3. Decisions

- **TLS only, refused before connecting.** `TRUENAS_URL` stays `https://host` (production needs no change there);
  `wss://host` also works. Anything else is refused before a socket opens: a login over plain `ws://` revoked the
  shared key on 2026-11-11.
- **The login needs a username.** `API_KEY_PLAIN` requires the name of the key's user (25.04 API docs). The
  production key (#2, made 2026-11-11) belongs to `truenas_admin`, as TrueNAS's own key list shows; `admin` returns
  `AUTH_ERR`. The home-server template sets `TRUENAS_USERNAME` (home-server #542 set `admin`; a follow-up corrects
  it).
  An empty value is refused with its own message, and each `auth.login_ex` failure (`AUTH_ERR`, `EXPIRED`,
  `OTP_REQUIRED`, `REDIRECT`) says what to check.
- **The snapshot query has two names.** Middleware source: 25.04 has only `zfs.snapshot.query`, 25.10 has both, 26
  has only `pool.snapshot.query`. The tool tries `pool.snapshot.query`, falls back on -32601 "Method does not
  exist", and puts the name that answered first. Each call falls back along its own copy of that order, so a
  concurrent reorder cannot make it give up early. So W1 works before and after the upgrade with no redeploy.
- **The listing asks for two properties.** `extra.properties: ["creation", "used"]` instead of every ZFS property.
  The tool description still says "about 20 s" until a live run measures the new time.
- **SMB sessions use `smb.status("ALL")`.** Only `ALL` attaches each session's `share_connections` (middleware
  `plugins/smb_/status.py`), and it is what REST's bodiless `POST /smb/status` asked for. A failed call now reads
  "Active SMB sessions: unavailable: <reason>", no longer "(0)", and `hdd_power_status` says when the disk inventory
  is missing (gate review, round 1).
- **`/health` is bounded as a whole.** `truenas_ping` runs as a task with one 5 s deadline for connect, login, ping
  and close; at the deadline it is cancelled and finishes closing in the background, since cleanup during a
  cancellation cannot be cut short again. Closing waits at most 2 s (the websockets default is 10 s), with an outer
  bound half a second later for a connection that ignores its own. A check whose caller is cancelled is also kept
  referenced until it has closed. The compose
  healthcheck allows 10 s.
- **A call's timeout starts once it is sent**, not while it queues for one of the 8 slots.
- **The API key never appears in an error.** Error text is redacted before it reaches a tool answer or a log.
- **TLS verification stays off by default** (`TRUENAS_VERIFY_SSL=false`, as before), because TrueNAS ships a
  self-signed certificate. TLS still keeps the key off the wire in clear; it does not stop a man in the middle on
  the LAN. Turning it on needs the NAS's certificate in `TRUENAS_CA_CERT`, which is a separate change.
- **The eval runner is not touched.** The two TrueNAS eval cases mock REST URLs, which the tools no longer call.
  Moving them to the fake is proposed unit W14 for lane evals; until it lands, those two cases fail (`make eval` is
  paid and not in CI).

## 4. Verified

- Tests: 140 in the three TrueNAS files, including a real `wss://` round trip against a local `websockets` server
  with a self-signed certificate (verification on, custom CA). Every test file that mentions TrueNAS, plus the docs
  and demo tests: 649 passed. `make lint` and
  `make typecheck` clean.
- Live, first try (owner's go, 2026-12-05 00:20 CET): from this Mac the local `.env` key #1 (revoked 2026-11-11)
  returned `AUTH_ERR` for `truenas_admin` and `admin`.
- Live with the production key (owner's go, 2026-12-05 01:31-01:35 CET): on infra, W1's code in a throwaway container
  of the deployed image, reading infra's `.env`. As `admin`: `AUTH_ERR`. The deployed REST tool still worked with the
  same key, and TrueNAS's key list showed the key belongs to `truenas_admin`. As `truenas_admin`: `core.ping` (0.44 s)
  and all five tools answered (0.4-1.7 s each); `disk.query` 8 disks, `pool.query` 3 pools; the snapshot query fell
  back to `zfs.snapshot.query` on 25.04.2.6 as expected; the listing for `tank` took 28 s cold, 3.3 s warm. No SMB
  session was open, so `share_connections` was not seen live.

## 5. Open

- `TRUENAS_USERNAME=truenas_admin` live on infra (home-server follow-up and `make infra`, owner's go) before the
  batch carrying W1 merges.
- W14 (lane evals): the eval runner's fake TrueNAS and the two TrueNAS cases.
- The main checkout's `.env` has `TRUENAS_URL=http://...` and the old key; local runs of the TrueNAS tools now refuse
  that URL.
