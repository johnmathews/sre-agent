# The public demo

The demo lets anyone try the agent without an account. It answers from a made-up homelab, never from the real one
([ADR-0008](adr/0008-the-public-demo-runs-on-made-up-data.md)). It runs inside the production instance, and
visitors start it without a login ([ADR-0009](adr/0009-the-public-demo-runs-in-the-production-instance.md)).

## Turning it on

| Setting | Default | Meaning |
| --- | --- | --- |
| `DEMO_ENABLED` | `false` | Off: `POST /auth/demo` answers 404 and every demo session ends. |
| `DEMO_FIXTURE_URL` | empty | The fixture server (below). It is the one host a demo request may reach. |
| `DEMO_ANTHROPIC_API_KEY` | empty | The demo's own key, with a spend limit set at Anthropic. |
| `DEMO_ANTHROPIC_BASE_URL` | empty | Where the demo's calls go. Empty: Anthropic's own API. Set: an Anthropic-compatible gateway (the home server's LLM gateway); `DEMO_ANTHROPIC_API_KEY` is then what the gateway accepts (its token for the demo, or the demo's real key, which it passes through). |
| `DEMO_MODEL` | `claude-sonnet-5-5` | The demo's model. |
| `DEMO_MAX_TURNS` | `8` | Agent turns per question. |
| `DEMO_DAILY_PER_ADDRESS` | `10` | Questions per client address per UTC day. |
| `DEMO_DAILY_TOTAL` | `100` | Questions per UTC day, all visitors together. |

The demo also needs the accounts store (`AUTH_DB_PATH`), which holds its sessions and counts. With
`DEMO_ENABLED=true` but no key, model or fixture URL, the server logs an ERROR and demo questions answer 503. They
never fall back to production's key or model.

## What a visitor can do

- `GET /auth/demo` answers `{"available": true, "daily_questions": N}` while `DEMO_ENABLED` is on, where N is
  `DEMO_DAILY_PER_ADDRESS`, and `{"available": false, "daily_questions": null}` while it is off. It needs no session
  and starts none; the sign-in screen asks it before offering the demo, and the demo banner states N.
- `POST /auth/demo` starts an anonymous demo session (the `sre_demo` cookie, one day). It needs an allowed
  `Origin`. One client address may start 20 demo sessions a day, after which it answers 429 `demo_cap`.
- `POST /ask`, `POST /ask/stream` and `GET /auth/me` admit a demo visitor. `/auth/me` answers
  `{"username": "demo", "demo": true}`.
- Every other route that needs a session answers 403 `demo`: `/conversations*`, `/report` and anything added
  later. The Upgrade Advisor's pages and `/mcp` keep their own Cloudflare Access checks.
- The demo keeps no history. Each question starts a new session id, and no conversation file is written.
- A question past either cap answers 429 `demo_cap` before any model call. A missing demo agent answers 503
  `demo_unavailable`.
- When a demo question fails, the visitor sees a fixed message: on an exception, and on an error result
  from the model API (a spent or invalid key, a rate limit). The original is in the log only.

## How the demo stays on made-up data

The demo shares the process that holds the real backends' URLs and tokens, so `src/agent/demo.py` keeps it away
from them in layers. Each layer fails closed, and `tests/test_demo_isolation.py` tests each one:

1. **Its own agent.** The demo agent uses the demo key and model, `DEMO_MAX_TURNS`, no documentation MCP, and its
   own system prompt (`src/agent/demo_system_prompt.md`), which describes only the made-up homelab and the demo's
   tools. Its
   claude CLI child gets:
   - no built-in tool (`tools=[]`) and no settings sources;
   - an empty home and working directory;
   - an empty config directory, so a spent or wrong key fails instead of finding production's login;
   - an environment with every inherited variable blanked except `PATH`, locale, `TZ`, `TMPDIR` and `TERM`. The
     SDK starts the CLI with the server's whole environment and can only override variables, so each one is
     overridden with an empty value, again on every call (`demo_cli_env`);
   - `ANTHROPIC_BASE_URL` set to `DEMO_ANTHROPIC_BASE_URL`, or blank, never a value the server inherited.

   `DEMO_ANTHROPIC_BASE_URL` is the demo's own setting, not `ANTHROPIC_BASE_URL` on the container: the chat path's
   CLI runs on the owner's subscription login, which must never go to the gateway, and `build_sdk_options` blanks
   `ANTHROPIC_BASE_URL` and `ANTHROPIC_API_URL` in that CLI's environment. The outbound guard (layer 3) checks
   `httpx` requests in the server process only; the CLI child's model calls go to the base URL (or Anthropic).

   Its tool server offers only `DEMO_TOOLS`, and every handler on it runs inside the demo context, whatever context
   the SDK calls it from. Production's OAuth refresh is skipped in demo requests.
2. **Its own settings.** Inside the demo context, `get_settings()` returns `demo_view()`. That is built from an
   allowlist of fields (`DEMO_KEPT_FIELDS`), never by copying production's settings. Every backend URL becomes a
   path on the fixture server (`/prometheus`, `/grafana`, `/loki`, `/proxmox`, `/pbs`, `/truenas`), every token a
   placeholder, and history, memory, the documentation MCP and the Upgrade Advisor are off. The production settings
   stay cached underneath, and every tool reads `get_settings()` at call time: no tool keeps a client, header or
   setting from startup.
3. **An outbound guard.** Inside the demo context, an `httpx` request (async or sync) to any host but the fixture
   server raises `DemoEgressRefusedError` before it is sent, and logs an ERROR naming the host. The error
   itself does not name it. The check sits on every hop, redirects included.
4. **Tools by name.** Every tool in the registry is either in `DEMO_TOOLS` or in `DEMO_REFUSED` with a reason, and
   a test fails on any tool in neither. Each demo tool is run in the demo context against a mocked fixture
   server: it must reach that host and no other. Refused:
   - runbook search, which embeds through a third-party API;
   - the memory tools, which hold the owner's data;
   - the upgrade status tool, which is owner-only;
   - the conversation tools, which are MCP only;
   - the TrueNAS tools, which send their key only over https; the fixture server is plain http inside the demo
     network. `hdd_power_status` still works from Prometheus, and shows disks by device ID.

## The fixture homelab

The demo answers from a small invented homelab (`src/demo_fixture/`): one Proxmox node with seven running guests
and one stopped, 18 containers, a NAS with two HDD pools, and a Proxmox Backup Server datastore.
`scenario.py` defines it all. Every value there is a function of the clock, and every incident repeats on a fixed
schedule, so stored history and live answers always agree:

- `immich-server` runs out of memory every three hours: heap warnings, the OOM kill (exit code 137) and a restart,
  with Gatus, the probe and the reverse proxy failing briefly each time;
- the nightly backup of the `immich` container fails, so its last good backup is eight days old;
- the backup datastore is 87% full;
- the node exporter on `home-assistant` is down;
- the `tank` disks spin down overnight, and the `backup` disks spin up only for the backup window;
- two images have newer tags.

Three services run it, on one Docker network marked `internal`, shared only with sre-agent. Nothing on it has a
route to the internet or to another network, and no service publishes a port:

| Service | What it is |
| --- | --- |
| fixture | The sre-agent image running `python -m src.demo_fixture`, with no secret, importing nothing from the server's own code. Port 8090 is what the agent calls (`DEMO_FIXTURE_URL`): the Proxmox, PBS and Grafana APIs, and GET requests for a short list of read-only Prometheus and Loki paths, passed to the demo Prometheus and Loki within the limits below. Port 8091 serves what the demo Prometheus scrapes (`/metrics/<job>`) and its first-start history (`/backfill`); the outbound guard allows only the agent's port, so no demo tool reaches it. The fixture also pushes the made-up logs to Loki every 15 seconds. |
| demo Prometheus | `prom/prometheus`, scraping only the fixture (`demo/prometheus.yml`, generated from `src/demo_fixture/targets.py`). On its first start it loads two days of history (a week for disk states) from `/backfill` with `promtool`. Retention is 7 days. |
| demo Loki | `grafana/loki`, single binary, 7 days of retention (`demo/loki.yml`). The fixture backfills six hours of logs when it starts. After a restart Loki refuses the part it already holds newer lines for (`entry too far behind`, logged as an error by the demo Loki), and the fixture moves on. |

The fixture reads its own environment, set in the compose file. These are not server settings, so `.env.example`
leaves them out:

| Variable | Default | Meaning |
| --- | --- | --- |
| `DEMO_PROMETHEUS_UPSTREAM` | empty | The demo Prometheus. Empty: its proxied paths answer 503. |
| `DEMO_LOKI_UPSTREAM` | empty | The demo Loki. Empty: its proxied paths answer 503 and no logs are pushed. |
| `DEMO_PUSH_LOGS` | `true` | Push the made-up logs to Loki every 15 seconds. |
| `DEMO_FIXTURE_PORT` | `8090` | The port the agent calls. |
| `DEMO_FIXTURE_SCRAPE_PORT` | `8091` | The port the demo Prometheus scrapes. |

`DEMO_FIXTURE_URL` points at the fixture's port 8090; the agent's settings in a demo request route every backend
through it (`/prometheus`, `/loki`, `/proxmox`, `/pbs`, `/grafana`).

### Limits

A visitor's question becomes the model's query, so each layer caps what one query can cost:

| Where | Limit |
| --- | --- |
| fixture proxy (`check_query`) | Refuses a range over 8 days, more than 11,000 points, or more than 1,000 log lines, before anything is forwarded. Waits at most 12 seconds for an answer and drops one over 4 MB. The refusal says what to change, so the model can retry. |
| demo Prometheus | `--query.max-samples=2000000`, `--query.timeout=10s`, `--query.max-concurrency=4`. |
| demo Loki | `limits_config`: 193h query length and lookback, 500 series, 1,000 lines, 10 s timeout, a parallelism of 2 and 2 concurrent queries; ingestion and stream caps. |
| every container | `mem_limit` (fixture 128 MB, Prometheus and Loki 256 MB each), `cpus` (0.5, 1, 1), `pids_limit: 128`, `restart: unless-stopped`. |

`tests/test_demo_fixture.py` checks the proxy's limits and reads `demo/docker-compose.yml` and `demo/loki.yml` for
the internal network, the missing published ports and every limit above. Production must have the same shape.

## Running it locally

```bash
docker compose -f demo/docker-compose.yml up -d --build --wait
docker compose -f demo/docker-compose.yml --profile check run --rm --build check
```

`scripts/demo_check.py` runs every demo tool as a demo request against the stack, from inside the demo network,
with placeholder production settings and the outbound guard installed, and prints each answer. It exits non-zero
when a tool raises, answers with an error, or has no case. `tests/test_demo_fixture.py` covers the scenario,
exporters, logs, backfill, server and limits without Docker, and runs the Proxmox, PBS and Grafana tools against the
fixture app.

## In the web UI

The sign-in card offers "Try the demo" under an "or" when the server runs it. A demo visitor sees a banner over the
chat and four example questions, and none of the account-only parts: saved conversations, search, the health
panel. The owner chose this layout from a mockup. The UI's nginx forwards `/api/auth/demo` and sends a
Content-Security-Policy that blocks remote images, so an answer cannot load one: `docs/web/api-integration.md`,
"The public demo", and `docs/web/deployment.md`, "Content-Security-Policy".

## Client addresses

The per-address counts use `CF-Connecting-IP`, which Cloudflare sets. A missing or unparseable value counts as a
single shared address, so leaving the header off gains nothing. The value can only be trusted when the web UI's
container is reachable through cloudflared alone. That is a requirement on the infra VM's compose file, as for the
other public hosts. The daily total, and the key's spend limit at Anthropic, bound the cost whatever any header
says.

## Turning it off

Set `DEMO_ENABLED=false` and restart. `POST /auth/demo` then answers 404, and existing demo cookies are no longer
accepted (401).

## Source

`src/agent/demo.py` (tools, guard, demo agent), `src/agent/demo_system_prompt.md`, `src/config.py` (`demo_view`,
`demo_context`), `src/api/demo.py` (sessions, caps, client address), `src/api/auth.py` (`POST /auth/demo`,
`require_visitor`), `src/api/main.py` (`/ask` and `/ask/stream`), `src/demo_fixture/` (the fixture homelab),
`demo/` (its Prometheus, Loki and local compose files), `scripts/demo_check.py`.
