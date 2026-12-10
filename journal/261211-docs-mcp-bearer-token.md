# A bearer token for the documentation MCP

> Purpose: why the agent now sends `Authorization: Bearer <token>` to the documentation MCP server, and how it is
> configured.

## 1. Why

The documentation server (johnmathews/documentation#21) is gaining a public, read-only scope: a request it cannot
identify sees only the sources marked public. It identifies callers by a Cloudflare Access JWT (through the tunnel)
or, for callers on the LAN, by a static bearer token it stores only as a SHA-256. The agent calls it on the LAN with
nothing but a URL, so once the server enforces access the agent would silently lose every private source, including
the home-server docs it needs most.

## 2. Change

- `DOCUMENTATION_MCP_TOKEN` (`documentation_mcp_token`, default empty). When set, `build_sdk_options` adds
  `headers: {"Authorization": "Bearer <token>"}` to the `docs` MCP server config; surrounding whitespace is dropped,
  and a blank value sends no header, as before.
- The public demo is unchanged: `demo_view` builds from an allowlist, so the token is empty there, and the demo agent
  never gets the documentation MCP at all.
- The Agent SDK passes MCP config to the CLI as `--mcp-config` JSON on its command line, so the token is visible in
  the container's process list. That is the same trust boundary as the environment variable itself.

## 3. Rollout

The token comes from the home-server vault through infra's `.env` (home-server PR for documentation run W10). The
server runs in `log` mode first, so nothing changes for the agent until it moves to `enforce`, and only after its
logs show the agent identified by name.
