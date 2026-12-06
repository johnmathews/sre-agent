# The demo's own base URL, and none for the subscription

> Purpose: why the public demo got `DEMO_ANTHROPIC_BASE_URL`, and why the chat path's CLI now blanks the base-URL
> variables. Part of work unit W5 of the LLM gateway run in the home-server repo (manual-20261206T112210Z).

## 1. Why

The home server is getting one LLM gateway on the infra VM: an Anthropic-compatible proxy that counts usage per app
and per person and picks which key pays. An app moves onto it with a base URL and a gateway token. For the
LangChain paths (incident, advisor and report text), `ChatAnthropic` reads `ANTHROPIC_BASE_URL` from the
environment, so the container can set it. The demo and the chat path cannot simply follow:

- The demo runs the Agent SDK's claude CLI with its own API key, in an environment built from scratch
  (`demo_cli_env` blanks every inherited variable), so a container-wide `ANTHROPIC_BASE_URL` never reaches it.
- The chat path runs the same CLI on the owner's subscription login. The SDK merges `options.env` over the server's
  environment, so a container-wide `ANTHROPIC_BASE_URL` would have sent the subscription's calls to the gateway.

## 2. What changed

- New setting `DEMO_ANTHROPIC_BASE_URL` (`Settings.demo_anthropic_base_url`, default empty), in `DEMO_KEPT_FIELDS`
  so the demo view carries it. `build_demo_agent` puts it in the demo CLI's env as `ANTHROPIC_BASE_URL`, blank when
  unset. It survives the per-call cleaning because `demo_cli_env` overlays the options' own env last.
- `build_sdk_options` blanks `ANTHROPIC_BASE_URL` and `ANTHROPIC_API_URL` next to `ANTHROPIC_API_KEY`, so the
  chat path's CLI always goes to Anthropic whatever the container sets.
- Tests in `tests/test_demo_isolation.py`: the demo env carries the URL when set and a blank when not (even with
  `ANTHROPIC_BASE_URL` in the process env); the spawned CLI child really gets it; the demo view keeps it; the
  production options blank both variables. Four were red before the change; the "blank when unset" case already
  held, through `demo_cli_env`.
- Docs: `docs/demo.md` (settings table, layer 1), `docs/dependencies.md` (SDK path), `.env.example`.

## 3. Decisions

- **The demo's own setting, not the SDK variable.** Matches `DEMO_ANTHROPIC_API_KEY` and `DEMO_MODEL`: the demo
  never borrows a production value, and a production value never reaches the demo.
- **Setting `ANTHROPIC_BASE_URL` in the demo CLI's env is intended.** The demo authenticates with an API key, never
  a login (its config directory is empty), so the gateway sees a normal API-key call. The gateway passes a real
  `sk-ant-api` key through as `byo` (contract C2), so the demo's key can stay its own, as W5 plans.
- **Blank the subscription's base URL now**, before any container sets one. It costs two env entries and removes
  the one way the W5 rollout could put the owner's login on the gateway.

## 4. Open

- The CLI sends its own `metadata.user_id`, which the gateway reads before the `x-llm-user` header (C3), so demo
  calls through the gateway will not arrive as the literal `demo` user: the gateway will count them as `other`.
  If per-user counts for the demo matter, give the demo its own gateway app (its own token) when it moves.
