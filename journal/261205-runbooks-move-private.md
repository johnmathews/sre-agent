# Homelab runbooks leave the public repo

`runbooks/` held 87 lines with LAN addresses and 12 with the root domain in this public repo, and the guard test
skipped the folder (#39). Unit W13 of the issue sweep (run manual-20261204T230120Z, lane runbooks).

## Decisions

- **18 move, 2 stay (owner, 2026-12-05).** The 18 homelab runbooks now live in the private home-server repo
  (`roles/infra_vm/files/sre-runbooks/`, home-server #541). The two about sre-agent itself,
  `rebuilding-the-vector-store.md` and `triaging-webapp-stream-failures.md`, hold no addresses and stay: the code's
  error messages, the index alert, the readme and the docs point to them, and the public image keeps a working index
  of its own.
- **Loaded through `EXTRA_DOCS_DIRS`, no code change.** Ansible copies the runbooks to `/srv/infra/sre-runbooks/` and
  mounts them read-only at `/app/homelab-runbooks` in sre-agent and sre-ingest; `.env` sets
  `EXTRA_DOCS_DIRS=/app/homelab-runbooks`. The index fingerprint already covers every source directory, so an edit
  there rebuilds the index within 10 minutes with no restart.
- **The home-server side went live first.** Deployed 2026-12-05 00:30 CET (`make infra t=sre` from home-server
  `752b5e6`), before this commit joins a batch, so the agent never runs without the homelab runbooks. Until this
  commit deploys, the index holds the 18 twice and a search can return a passage twice.
- **The guard covers everything but `uv.lock`.** `tests/test_no_lan_addresses.py` drops its `runbooks/` skip.
- **History stays.** Git history still holds the old addresses; rewriting it is a separate owner decision.
- **The home-server copy fixed one stale row.** Its `test_kuma_retired.py` caught the retired Uptime Kuma route in
  the Traefik runbook.

## Verified

- Lifting the skip turned the guard red with the 18 files present; after deleting them it passes
  (`tests/test_no_lan_addresses.py`, `tests/test_embeddings.py`: 35 passed).
- No tracked file outside `journal/` and `docs/archive/` names a deleted runbook (`git grep`).
- Live after the home-server deploy: sre-agent has 18 files at `/app/homelab-runbooks` (read-only) and
  `EXTRA_DOCS_DIRS=/app/homelab-runbooks`; its log shows the rebuild, 562 chunks from 38 files (20 in the image, 18
  from the mount); `runbook_search` through `/mcp` returns `traefik-reverse-proxy.md` chunks, each twice. Only
  sre-agent was recreated.
