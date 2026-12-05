# TrueNAS eval cases answer over JSON-RPC

W1 (#38) moved the TrueNAS tools from REST to JSON-RPC over `wss://`. The eval runner still faked TrueNAS with respx
REST mocks, which a websocket never reaches, so `truenas-pool-health` and `truenas-nfs-shares` would fail on the tool
the first time anyone ran `make eval`. W14 moves them onto W1's `FakeTruenas`.

## Decisions

- **A `truenas:` map on the case, method → result**, next to `mocks:`. The JSON-RPC results have the REST shapes, so
  the bodies moved unchanged; only the keys changed (`pool.query`, `pool.dataset.query`, `sharing.nfs.query`,
  `sharing.smb.query`).
- **Every case runs with its own `FakeTruenas`**, answers or not. Outside pytest there is no conftest guard, so
  without it a case could try a real connection; with it, an unlisted method gets "Method does not exist", the
  JSON-RPC counterpart of the 503 catch-all. The previous connector is restored after the case.
- **Fake settings gain `truenas_username`.** `auth.login_ex` refuses to start without one.
- **The judge sees the answers**, as `TrueNAS <method>: <result>` lines, as it sees the HTTP mocks.
- **No other case changes.** Five cases mention "truenas", but only as a Prometheus or Loki hostname label. A loader
  test now refuses a TrueNAS REST mock in any case, and a `truenas:` map without `required_services: [truenas]`.

## Verified

- `tests/test_eval_integration.py::TestTruenasCases`: both shipped cases run through `run_eval_case` with a mocked
  model and judge, and the tool output carries the fake's pools, datasets and shares. Written first: six tests failed
  for the right reasons (login refused for want of a user, no `truenas` field). Removing the fake install from the
  runner fails three of them.
- `tests/test_eval*.py`: 48 passed. `make lint` and `make typecheck` clean. No paid `make eval`: the owner's call.
