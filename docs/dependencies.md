# Dependencies

## Python Packages

### Runtime

| Package             | Purpose                                                                                     |
| ------------------- | ------------------------------------------------------------------------------------------- |
| `langchain`           | Agent framework — tool orchestration, prompt management, agent graph                        |
| `langchain-anthropic` | Anthropic LLM integration for LangChain (ChatAnthropic)                                     |
| `langchain-openai`    | OpenAI LLM integration for LangChain (ChatOpenAI)                                           |
| `langchain-chroma`  | Chroma vector store integration for RAG retrieval                                           |
| `fastapi`           | HTTP backend — `/ask`, `/health`, `/report` and the other endpoints, and mounts `/mcp`      |
| `uvicorn`           | ASGI server for FastAPI                                                                     |
| `httpx`             | Async HTTP client for the tool API calls (Prometheus, Grafana, Loki, Proxmox, PBS)          |
| `websockets`        | The TrueNAS JSON-RPC client over `wss://` (`src/agent/tools/truenas_rpc.py`)                |
| `pydantic`          | Data validation for tool input schemas and API models                                       |
| `pydantic-settings` | Environment variable loading with validation                                                |
| `python-dotenv`     | `.env` file parsing (used by pydantic-settings)                                             |
| `pyyaml`            | YAML parsing (runbook frontmatter, eval cases)                                              |
| `prometheus-client` | Self-instrumentation — expose Prometheus metrics at `/metrics`                              |
| `apscheduler`       | Scheduled report generation — `AsyncIOScheduler` with cron triggers                         |
| `pyjwt[crypto]`     | Verifies the Cloudflare Access JWT (RS256) for the `/mcp` access check and Upgrade Advisor approvals (`src/upgrades/access.py`) |
| `fastmcp`           | MCP server mounted at `/mcp` (`src/api/mcp_server.py`), with its `ToolCallObserver` middleware |
| `claude-agent-sdk`  | Agent path when `LLM_PROVIDER=anthropic`, the one production runs (`src/agent/sdk_agent.py`, `src/agent/mcp_tools.py`) |
| `anthropic`         | Anthropic SDK under `langchain-anthropic`; `src/agent/llm.py` classifies its errors for retry. 2.x sends through `httpx2`, which `respx` does not mock |
| `openai`            | OpenAI SDK under `langchain-openai`; declared so its major is capped. 3.x sends through `httpx2`, which `respx` does not mock |
| `starlette`         | ASGI types and `StreamingResponse`, imported directly by `src/api/main.py`                  |
| `langchain-core`    | Tool, message and callback base classes, imported directly across `src/`                    |
| `langgraph`         | `MemorySaver` checkpointer for the OpenAI agent path and the evals, imported by `src/agent/agent.py` |
| `iptocc`            | Offline IP-to-country for the weekly report's archived outside visitors by country, no longer shown in the email since 2026-12-08 (`src/report/countries.py`): RIR delegation data embedded in the wheel, no key or download. MIT OR Apache-2.0 |
| `tzdata`            | Its `zoneinfo/iso3166.tab` (public domain) names the country codes `iptocc` returns (`src/report/countries.py`) |

### Version caps

Every package the code imports is declared, and the ones whose next major would break it are capped. A routine
`uv lock --upgrade` then stays inside the majors this code is written for. Moving past a cap is a deliberate change
with its own migration.

The constraints are those in `pyproject.toml`. The locked versions are those in `uv.lock` on 2026-11-28, except the
anthropic, openai, fastmcp and mcp rows (2026-12-05).

| Package                                         | Constraint       | Locked   | Why the cap                                                                                           |
| ----------------------------------------------- | ---------------- | -------- | ----------------------------------------------------------------------------------------------------- |
| `anthropic`                                     | `>=2.17,<3`      | 2.17.0   | 2.x sends every credential as `Authorization: Bearer` and goes through `httpx2`; `tests/test_llm.py` checks both on the wire. A 3.x is a new major |
| `openai`                                        | `>=3.63,<4`      | 3.63.0   | 3.x sends through `httpx2`; langchain-openai 1.8 supports it (`langchain_openai/_compat.py`). `tests/test_llm.py` and `tests/test_embeddings.py` check the chat and embeddings requests on the wire. A 4.x is a new major |
| `fastmcp`                                       | `>=4.2.7,<5`     | 4.2.7    | 4.x runs on MCP SDK 2 and gives every tool a default `title` (from its name) in `tools/list`; the contract snapshot records it. A 5.x is a new major |
| `mcp` (uv `constraint-dependencies`, not a direct dependency) | `>=2.3,<3` | 2.3.0 | fastmcp's MCP SDK, also used by claude-agent-sdk (which supports 1.x and 2.x). 2.x renames the Python fields to snake_case (`read_only_hint`, `input_schema`, `is_error`); the wire keeps camelCase. The contract snapshot dumps `by_alias`, so it records the wire names |
| `claude-agent-sdk`                              | `>=0.2.121,<0.3` | 0.2.189  | 0.x minor bumps break the API. Floor 0.2.121 fixes GHSA-h4mw-j7qp-8mwm (`resume` flag injection; this code passes no `resume`). Bundles Claude Code CLI 2.1.332 |
| `starlette`                                     | `>=1.3.1,<2`     | 1.10.0   | The ASGI middleware and the manual `/mcp` lifespan entry in `src/api/main.py`. The floor is the first release free of its known advisories |
| `fastapi`                                       | `>=0.115,<1`     | 0.162.4  | A 1.0 is a new major. 0.162 already hid included routers from `app.routes`                           |
| `pyjwt[crypto]`                                 | `>=2.15,<3`      | 2.15.1   | The Access JWT checks (`src/upgrades/access.py`, used by `/mcp` and approvals) must not change under a lock refresh. Floor 2.15 fixes the 2.12 advisories |
| `langchain`                                     | `>=0.3,<2`       | 1.5.0    | The agent API in `src/agent/`                                                                         |
| `langchain-core`                                | `>=1.7,<2`       | 1.9.1    | Tool, message and callback base classes across `src/`                                                 |
| `langgraph`                                     | `>=1.2,<2`       | 1.2.20   | The graph and checkpointer API in `src/agent/agent.py`                                                |
| `langchain-anthropic`                           | `>=0.3,<2`       | 1.9.0    | Chat model class built in `src/agent/llm.py`. 1.9 passes `temperature` to anthropic 2.x through `extra_body` |
| `langchain-openai`                              | `>=1.1.9,<2`     | 1.8.7    | `ChatOpenAI` in `src/agent/llm.py` and `src/eval/judge.py`, and `OpenAIEmbeddings` in `src/agent/retrieval/embeddings.py` |
| `langchain-chroma`                              | `>=0.2,<2`       | 1.1.0    | Vector store class in `src/agent/retrieval/`                                                          |
| `apscheduler`                                   | `>=3.10,<4`      | 3.11.2   | 4.x is a rewrite of the scheduler API `src/report/scheduler.py` uses                                  |
| `iptocc`                                        | `>=3.3.197,<4`   | 3.3.197  | 3.0 was a rewrite (`country_code` returns `None` on a miss); a 4.x is a new major. It releases nightly with fresh registry data, so Dependabot's weekly lockfile update keeps the countries current |

The other runtime packages (`uvicorn`, `httpx`, `pydantic`, `pydantic-settings`, `python-dotenv`, `pyyaml`,
`prometheus-client`, `tzdata`) carry a floor only. sre-agent #37 moved anthropic, openai, fastmcp and mcp past their old caps
(2026-12-05); each later major is its own migration.

Check after any lock change:

```bash
uv export --frozen --no-hashes --all-groups --no-emit-project | uvx pip-audit -r /dev/stdin --no-deps --disable-pip
uv lock --upgrade --dry-run   # no capped package should move to a new major
```

On 2026-11-28 the audit reports 5 advisories, all in `chromadb` (locked 1.5.0), and none has a fixed release: 1.5.9,
the newest, is still in range. All of them are in Chroma's HTTP server (the collections API and
`SimpleRBACAuthorizationProvider`). This code only opens the store in-process with `chromadb.PersistentClient`
(`src/agent/retrieval/index.py`) and runs no Chroma server, so none is reachable. Upgrade once a fixed release ships.

### Automated updates and the CI audit

- **Dependabot** (`.github/dependabot.yml`) opens one grouped pull request each Monday per ecosystem: `uv` at the root
  and `npm` in `web/`. Both take minor and patch updates only; majors are ignored. The `uv` side uses
  `versioning-strategy: lockfile-only`, so it changes `uv.lock` and never the caps above. Repo-level Dependabot
  security alerts and security updates stay on.
- **The CI `audit` job** (`.github/workflows/ci.yml`) runs the `pip-audit` command above and `npm audit --omit=dev` in
  `web/` on every push and pull request. It fails when any advisory has a fixed release and prints the rest, so the
  `chromadb` advisories above show in its log without failing it. `build` and `web-build` do not wait for it: a new
  upstream advisory turns the check red without holding back a deploy.

To run the web audit locally: `cd web && npm audit --omit=dev`.

### Development

| Package          | Purpose                                                    |
| ---------------- | ---------------------------------------------------------- |
| `mypy`           | Static type checking (strict mode)                         |
| `ruff`           | Linting and formatting                                     |
| `pytest`         | Test framework                                             |
| `pytest-asyncio` | Async test support (all tools are async)                   |
| `respx`          | HTTP mocking for httpx (integration tests, eval framework) |
| `types-PyYAML`   | Type stubs for PyYAML                                      |
| `coverage`       | Runs the suite under `make test` and fails it below `fail_under` in `pyproject.toml` (the coverage floor) |

## LLM Provider & Model Selection

The LLM provider is selected via `LLM_PROVIDER` in `.env` (`openai` or `anthropic`, default: `openai`). The model is
configured per-provider via `OPENAI_MODEL` or `ANTHROPIC_MODEL`.

The LLM factory in `src/agent/llm.py` centralises provider selection: the openai agent path, the report generator
and `ask_text()` call `create_llm()` instead of constructing provider classes directly. The eval judge builds its own
`ChatOpenAI` on openai and goes through the Claude Agent SDK on anthropic (#78).

### OpenAI Models

| Model          | Speed             | Tool Use Quality                           | Cost (per 1M tokens in/out) | Best For                              |
| -------------- | ----------------- | ------------------------------------------ | --------------------------- | ------------------------------------- |
| `gpt-4o-mini`  | Fast (~2-5s)      | Good — handles most tool routing correctly | ~$0.15 / $0.60              | Day-to-day use, cost-sensitive        |
| `gpt-4.1-mini` | Fast (~2-5s)      | Good — similar to 4o-mini, newer           | ~$0.40 / $1.60              | Budget-friendly upgrade               |
| `gpt-4o`       | Moderate (~5-10s) | Very good — better PromQL construction     | ~$2.50 / $10.00             | Complex queries, multi-step reasoning |
| `gpt-4.1`      | Moderate (~5-10s) | Excellent — best at multi-step tool use    | ~$2.00 / $8.00              | Debugging, incident investigation     |

### Anthropic Models

| Model                          | Speed             | Tool Use Quality                    | Cost (per 1M tokens in/out) | Best For                                      |
| ------------------------------ | ----------------- | ----------------------------------- | --------------------------- | --------------------------------------------- |
| `claude-sonnet-4-20250514`     | Moderate (~3-8s)  | Excellent — strong tool use + reasoning | ~$3.00 / $15.00             | Day-to-day use (default for Anthropic)        |
| `claude-haiku-4-20251001`      | Fast (~1-3s)      | Good — fast, cost-effective         | ~$0.80 / $4.00              | High-volume, cost-sensitive                   |
| `claude-opus-4-20250514`       | Slower (~5-15s)   | Excellent — best reasoning          | ~$15.00 / $75.00            | Complex debugging, deep investigation         |

With a Claude Max/Pro subscription, Anthropic API access is included (generate a token via `claude setup-token`). In
this case the per-token costs above don't apply — the subscription covers usage at a flat rate.

### Tradeoffs

- `gpt-4o-mini` is the cheapest option and handles straightforward questions well (alert summaries,
  listing VMs, runbook lookups). It struggles with complex PromQL construction and multi-step reasoning.
- `gpt-4o` / `gpt-4.1` / `claude-sonnet-4` produce better PromQL (e.g., correctly using `topk()`, `avg_over_time()`,
  `by (label)`) and handle follow-up questions more reliably, but each query costs significantly more.
- For development and testing, `gpt-4o-mini` is recommended. Switch to a larger model for demos or when query quality
  matters more than cost.
- For Claude Max subscribers, `claude-sonnet-4` is effectively free beyond the subscription cost.

## External Services

### Required

| Service            | What it provides                                   | Auth                                                    |
| ------------------ | -------------------------------------------------- | ------------------------------------------------------- |
| **OpenAI API**     | LLM inference (when `LLM_PROVIDER=openai`)         | API key (`OPENAI_API_KEY`)                              |
| **Anthropic API**  | LLM inference (when `LLM_PROVIDER=anthropic`)      | API key or OAuth token (`ANTHROPIC_API_KEY`)            |
| **Prometheus**     | Metrics storage and PromQL query engine             | None (HTTP)                                             |
| **Grafana**        | Unified alerting (alert states + rule definitions)  | Service account token (`GRAFANA_SERVICE_ACCOUNT_TOKEN`) |

Only one LLM provider is required — set `LLM_PROVIDER` to select which one.

### Optional

| Service                   | What it provides                                          | Auth                                                           |
| ------------------------- | --------------------------------------------------------- | -------------------------------------------------------------- |
| **Loki**                  | Log aggregation, LogQL queries, change correlation        | None (HTTP)                                                    |
| **TrueNAS SCALE**         | ZFS pools, NFS/SMB shares, snapshots, system status, apps | API key and its user (`TRUENAS_API_KEY`, `TRUENAS_USERNAME`)   |
| **Proxmox VE**            | VM/container config, node status, task history            | API token (`PROXMOX_API_TOKEN` as `user@realm!tokenid=secret`) |
| **Proxmox Backup Server** | Backup status, datastore usage, backup tasks              | API token (`PBS_API_TOKEN` as `user@realm!tokenid=secret`)     |

### Upgrade Advisor services (optional, all off unless configured)

| Service                 | What it provides                                              | Auth                                                              |
| ----------------------- | ------------------------------------------------------------- | ----------------------------------------------------------------- |
| **What's Up Docker API** | Pending updates (running and candidate digest) and the deploy trigger | Basic auth (`UPGRADE_ADVISOR_WUD_USERNAME` / `_PASSWORD`)  |
| **GitHub API**          | Release notes and regression issues for the candidate version | Optional token (`UPGRADE_ADVISOR_GITHUB_TOKEN`); anonymous if empty |
| **Container registry**  | Digests a tag points at (index and platform manifests)        | Anonymous bearer token; token realm must be https and on the registry host, `auth.docker.io` or `ghcr.io` |
| **Cloudflare Access**   | Signing keys (JWKS) for the approval-page JWT                 | None (public certs endpoint of `CF_ACCESS_TEAM_DOMAIN`)           |

All HTTP reads are size-capped while streaming. See [architecture.md](architecture.md#upgrade-advisor).

### Incident explainer services (optional, all off unless configured)

| Service          | What it provides                                                                          | Auth                                                        |
| ---------------- | ----------------------------------------------------------------------------------------- | ----------------------------------------------------------- |
| **Gatus API**    | An endpoint's check results and events (`GET /api/v1/endpoints/{key}/statuses`) at `GATUS_URL` | None                                                   |
| **Pushover API** | Delivery of the explanation push (`POST https://api.pushover.net/1/messages.json`)       | Application token (`PUSHOVER_APP_TOKEN`) and user key (`PUSHOVER_USER_KEY`) |
| **LLM**          | The verdict, through the configured LLM provider (`INCIDENT_MODEL` on Anthropic)          | The provider's existing credentials                         |

The evidence also reads Loki, Prometheus, Proxmox VE and the Upgrade Advisor database when those are configured. See
[incident-explainer.md](incident-explainer.md).

## Authentication Setup

### Anthropic API

Two authentication methods are supported, configured via `ANTHROPIC_API_KEY`:

**Regular API key** (`sk-ant-api03-*`): From [console.anthropic.com](https://console.anthropic.com) → API Keys.
Usage-based billing. Set `ANTHROPIC_API_KEY` to the key value. The anthropic SDK (2.x) sends it as `Authorization: Bearer`.

**OAuth token** (`sk-ant-oat*`): From a Claude Max/Pro subscription via `claude setup-token`. Flat-rate billing
(included in the subscription). Two different code paths handle OAuth depending on the LLM provider:

**LangChain path** (`LLM_PROVIDER=openai` with Anthropic override, or direct `ChatAnthropic` usage): The agent
auto-detects the `sk-ant-oat` prefix and switches to OAuth mode in `src/agent/llm.py::create_anthropic_chat()`,
injecting `Authorization: Bearer`, `anthropic-beta`, `user-agent`, and `x-app` headers. These custom headers override
the Bearer header the SDK builds from the placeholder `api_key`; the SDK sends no `x-api-key` at all.

**SDK path** (`LLM_PROVIDER=anthropic`): The Claude Agent SDK spawns a CLI subprocess that reads OAuth credentials
from `$CLAUDE_CONFIG_DIR/.credentials.json`. Two critical details:

1. **`ANTHROPIC_API_KEY` must be stripped** from the subprocess environment. The CLI's auth precedence treats
   `ANTHROPIC_API_KEY` as an `X-Api-Key` header (item 3), which fails when the value is an OAuth token. The SDK
   options set `env={"ANTHROPIC_API_KEY": ""}` so the CLI falls through to OAuth credentials (item 5). They also
   blank `ANTHROPIC_BASE_URL` and `ANTHROPIC_API_URL`: the SDK merges `env` over the server's environment, so a base
   URL set on the container for the LangChain paths (the home server's LLM gateway) would otherwise send the
   subscription's calls there too. The public demo sets its own, `DEMO_ANTHROPIC_BASE_URL` ([demo.md](demo.md)).

2. **OAuth access tokens expire every ~8 hours.** The CLI does not auto-refresh them in headless/Docker environments.
   `src/agent/oauth_refresh.py` checks `expiresAt` before each query, and on a background timer
   (`keep_fresh`, every `CLAUDE_CREDENTIALS_CHECK_INTERVAL_S`, default 900 s), and refreshes via
   `POST https://api.anthropic.com/v1/oauth/token` using the stored refresh token. The `.claude` directory must be
   mounted read-write in Docker so the refreshed token can be saved.

The `ANTHROPIC_API_KEY` env var is still required by the `Settings` validator but is not used by the SDK path for
authentication — actual auth comes from the mounted credentials directory.

#### When the refresh token itself dies

The access token self-heals on every refresh, but the **refresh token** can die: revoked (re-login elsewhere,
logout, a server-side rotation) or expired (`"Refresh token expired"`). Either way the refresh endpoint returns
`400 invalid_grant`. This is *not* self-healing — a human must re-authenticate.

Expiry is what happened on 2026-10-24. Refresh then ran only before a query, the agent had no questions for two
months, and the refresh token aged out unspent while `/health` read "access token expired, will refresh on next call"
as healthy. The first signal was a user's failed question. The `keep_fresh` timer exists so the token is spent at
least once per access-token lifetime: a dead one is now found within ~8h, by the timer, not by a user. Recovery:

```bash
ssh <host>           # the Docker host with the mounted ~/.claude
claude login         # interactive OAuth — rewrites ~/.credentials.json (NOT `setup-token`, which is the LangChain path)
docker compose restart sre-agent
```

Three signals surface this, all backed by the same `oauth_refresh.py::get_token_health` check:

- **`/health`** — the `oauth_token` component flips from `healthy` to `unhealthy` with detail
  `"refresh token rejected by Anthropic (invalid_grant) — re-authenticate ..."`. The flag is keyed to the rejected
  token's hash, so it clears automatically once `claude login` writes a fresh token.
- **`sre_assistant_claude_credentials_healthy`** — 1 while the login is usable, 0 when a human must act
  (`degraded` or `unhealthy`). It is computed on every scrape, unlike `sre_assistant_component_healthy`, which only
  updates when `/health` is called. Exported only when `LLM_PROVIDER=anthropic`; absent otherwise.
- **The webapp** — a failed question returns the `llm_auth_failed` error (see `code-flow.md` → Structured error
  events), counted by `sre_assistant_agent_errors_total{reason="llm_auth_failed"}`.

The alert is the Grafana rule **"SRE agent: Claude login needs renewing"**: gauge `< 1` for 5 minutes, and a missing
series also fires. It sends a Pushover notification carrying the recovery commands above. The rule, and the Logins row on the Home
Server dashboard, live in Grafana and are documented in the home-server repo
(`documentation/grafana-alerting.md`), not here.

Do not alert on `sre_assistant_oauth_token_remaining_seconds < 0`. The access token lapses every ~8h by design and
the next refresh fixes it, so that alert would fire routinely and say nothing about whether a human is needed.

### Prometheus

No authentication required. Ensure the Prometheus instance is accessible from the machine running the agent.

### Grafana

Create a service account with Viewer role:

1. Grafana > Administration > Service Accounts > Add
2. Create a token
3. Set `GRAFANA_SERVICE_ACCOUNT_TOKEN` to the generated token

### Loki

No authentication required. Logs are collected by Alloy and shipped to Loki. The agent queries Loki's HTTP API directly.
Set `LOKI_URL` to the Loki base URL (e.g. `http://loki:3100`).

### TrueNAS SCALE

Create an API key:

1. TrueNAS web UI > top-right user icon > API Keys > Add, as the user the agent should act as. A user without
   two-factor login: the agent cannot answer a one-time-password prompt.
2. Copy the generated key
3. Set `TRUENAS_API_KEY` to the key value and `TRUENAS_USERNAME` to that user's name. The tools connect to
   `wss://<host>/api/current` and log in with `auth.login_ex` (`API_KEY_PLAIN`), which needs both.
4. Keep `TRUENAS_URL` on `https://` (or `wss://`). TrueNAS revokes a key it sees sent over plain `ws://`, and the
   tools refuse any other scheme before connecting.

### Proxmox VE

Create an API token:

1. Datacenter > Permissions > API Tokens > Add
2. User: `root@pam` (or a dedicated user with PVEAuditor role)
3. Uncheck "Privilege Separation" for full read access
4. Set `PROXMOX_API_TOKEN` to `user@realm!tokenid=secret-value` (uses `=` separator)

### Proxmox Backup Server

Create an API token:

1. Configuration > Access Control > API Token > Add
2. Set `PBS_API_TOKEN` to `user@realm!tokenid:secret-value` (uses `:` separator — different from PVE)

## TLS Configuration

Proxmox VE, PBS, and TrueNAS SCALE use self-signed certificates by default. The agent skips TLS verification by default
(`PROXMOX_VERIFY_SSL=false`, `PBS_VERIFY_SSL=false`, `TRUENAS_VERIFY_SSL=false`).

To enable verification with a custom CA:

```
PROXMOX_VERIFY_SSL=true
PROXMOX_CA_CERT=/path/to/proxmox-ca.pem
```

To use the system CA bundle (e.g., if you've added the Proxmox CA to your trust store):

```
PROXMOX_VERIFY_SSL=true
PROXMOX_CA_CERT=
```
