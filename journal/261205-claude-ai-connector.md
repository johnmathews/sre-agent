# The claude.ai connector reaches `/mcp` through Access managed OAuth

> Purpose: how the claude.ai connector went from never seen to working (#92), what was verified, and what is still
> open.

## 1. Why

ADR-0007 makes `/mcp` a first-class interface and the docs named the claude.ai connector as one of its clients, but no
claude.ai call had ever reached the server. Over the 30 days to 2026-12-05 the per-client metric showed only Claude
Code, Gatus, requests from before the AUD was set, and one anonymous request.

## 2. What we found

- John added a custom connector in claude.ai with the `/mcp` URL and empty OAuth fields. claude.ai said "Couldn't
  register with … sign-in service". Nothing reached the app: no new client in the metric, no new log line.
- Without a service token, Access answered `403` (HTML, no `WWW-Authenticate`) on `/mcp`, on both OAuth discovery
  paths and on `/register`, `/authorize` and `/token`. claude.ai connects to remote MCP servers only through OAuth, so
  it stopped at registration. sre-agent serves no OAuth endpoints of its own.
- John's other connectors that work from claude.ai (Library, the fitness tracker, Home Assistant) each run their own
  OAuth server behind an Access Bypass app.

## 3. Decision: Access managed OAuth, not an OAuth server in the app

Three options were weighed: Cloudflare Access's managed OAuth, making sre-agent its own OAuth server like Library, or
not supporting claude.ai. John chose managed OAuth.

- Access stays the outer gate, as ADR-0002 intends, and the in-app JWT check needs no change: managed OAuth forwards
  the same `Cf-Access-Jwt-Assertion` a browser sign-in gets.
- An OAuth server in the app would have meant an Access Bypass on `/mcp`, leaving the app's own code as the only gate in
  front of 37 tools, and a new ADR.

John changed the Access application in front of the MCP host: an Allow policy for himself, Managed OAuth on, allowed
redirect URIs `https://claude.ai/api/mcp/auth_callback` and `https://claude.com/api/mcp/auth_callback`, localhost and
loopback clients off. The Service Auth policy stayed.

## 4. Verified live (2026-12-05, production `e541f79`)

- Discovery now answers from outside: the authorization server is the team's `cloudflareaccess.com` domain, S256 only.
- An unauthenticated request, or one with a bogus service token, gets `401` with `WWW-Authenticate: Bearer` and a
  `resource_metadata` link. A browser gets a redirect to the Access sign-in page.
- Registering a client with a `localhost` redirect is refused (`redirect_uri is not allowed by the account
  configuration`), so Claude Code's OAuth offer on a bad service token fails, as `docs/mcp-clients.md` §10.3 now says.
- Service tokens still work: Claude Code and Gatus kept showing as `verified/claude-code` and `verified/gatus`.
- At 13:49:43 CET the connector's `get_current_time` logged `tool_call tool=get_current_time source=mcp
  client=unmapped-user outcome=success`, and the metric showed `access=verified client=unmapped-user`.

## 5. Open

- The Access application in front of the MCP host also covers the docs MCP host, so that host has managed OAuth too
  and one sign-in is valid on both.
- `MCP_CLIENT_NAMES` doesn't name John's email yet, so the connector shows as `unmapped-user`. The pair lives in
  home-server's `sre-mcp-access.env`.
- `MCP_ACCESS_MODE` is still `log`. The connector's JWT verifies, so moving to `enforce` would not cut it off.
