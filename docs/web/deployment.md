# Deployment

The frontend runs as a multi-stage Docker image: a Node 22 builder stage
compiles the Vue SPA, and an nginx 1.27 runtime stage serves the static
bundle and reverse-proxies the UI's API paths to the FastAPI backend.

## Which paths nginx forwards

nginx forwards `/api/<path>` to the backend as `/<path>` only for the paths the UI calls and the
Upgrade Advisor's approval pages, whose emailed link points at the UI's host:

- `/api/health`, `/api/ask/stream`
- `/api/conversations` and `/api/conversations/<id>` (`/api/conversations/search` included)
- `/api/auth/login`, `/api/auth/logout`, `/api/auth/me` and `/api/auth/demo` (the public demo)
- `/api/upgrades/batches/<id>` and `/api/upgrades/batches/<id>/view`

Every other path under `/api/` gets nginx's 404. The rest of the server (`/mcp`, `/ask`, `/report`,
`/metrics`, `/incidents/*` and the OpenAPI docs) is for callers that reach the server directly, not
through the UI's host. A new endpoint the UI calls goes into the regex `location` in
`docker/nginx.conf.template` and into `UI_PATHS` in `tests/test_web_nginx.py`; that test fails when
`web/src/api/` builds a path the list does not hold, and when a server route is neither listed nor
refused.

## Content-Security-Policy

nginx sends a Content-Security-Policy with the UI's own pages (`location /` and `/assets/`):

```
default-src 'self'; script-src 'self' https://static.cloudflareinsights.com; style-src 'self';
img-src 'self' data:; font-src 'self'; connect-src 'self'; manifest-src 'self'; worker-src 'self';
object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'
```

The page loads nothing from another origin but Cloudflare Web Analytics' beacon, and cannot be framed. Cloudflare's
edge injects the beacon script from `https://static.cloudflareinsights.com` into the page, so `script-src` admits
that origin; the beacon reports to this origin's `/cdn-cgi/rum`, so `connect-src` stays `'self'`.

Model answers are markdown, so an answer could hold a remote image (`![](https://...)`); `img-src` keeps the
browser from fetching it, which would tell a third party that the page was read. Loaded in a browser from the built image, the app runs under this policy
with no violation. An `add_header` inside a location drops the server-level ones, so both locations set the
policy; `tests/test_web_nginx.py` checks it is there, the same in both, and has no `unsafe-` source. The proxied
`/api/` paths, the Upgrade Advisor's approval pages among them, keep the server's own headers.

## Image

`ghcr.io/johnmathews/sre-webapp`, built from `web/` for `linux/amd64` by the
`web-build` job in `.github/workflows/ci.yml`. It runs on a push to `main`
that changed `web/`, after `web-test` (typecheck, ESLint and Playwright) passes.
WUD on the infra VM redeploys `sre-webapp` when `latest` moves.

Tags published:

| Tag                | Meaning                                         |
|--------------------|-------------------------------------------------|
| `latest`           | Most recent push to `main` that changed `web/`  |
| `sha-<commit>`     | Exact commit, full SHA                          |

The image's `org.opencontainers.image.source` label points at
`johnmathews/sre-agent`, and `revision` at the commit.

## Configuration

Single environment variable:

| Variable       | Default                   | Purpose                            |
|----------------|---------------------------|------------------------------------|
| `API_UPSTREAM` | `http://sre-agent:8000`     | Where nginx proxies the UI's API paths |

`API_UPSTREAM` is substituted into the nginx config at container start via
nginx's built-in `envsubst` entrypoint.

nginx resolves the upstream lazily (per-request) using Docker's embedded
DNS at `127.0.0.11`, so the webapp container starts cleanly even if the
backend isn't up yet.

## docker-compose

See [`docker-compose.demo.yml`](../../docker-compose.demo.yml) at the repo
root for a ready-to-run stack (webapp + sre-agent backend) using pre-built
GHCR images — nothing to build locally. [`docker-compose.yml`](../../docker-compose.yml)
builds both images from source.

Or add it to an existing stack:

```yaml
services:
  sre-webapp:
    image: ghcr.io/johnmathews/sre-webapp:latest
    ports:
      - "8080:80"
    environment:
      - API_UPSTREAM=http://sre-agent:8000
    depends_on:
      sre-agent:
        condition: service_healthy
    restart: unless-stopped
    mem_limit: 64m
```

The service must share a docker network with `sre-agent` so `sre-agent:8000`
resolves. The default `docker-compose.yml` user-defined network is fine.

## Running outside docker-compose

If you run the image somewhere without Docker's embedded DNS, edit
`docker/nginx.conf.template` and replace `127.0.0.11` with an appropriate
resolver (e.g. `8.8.8.8` for public DNS, or your host's resolver).

## Health check

The image exposes `HEALTHCHECK` that hits `http://localhost/` every 30s.
No dedicated `/health` endpoint — nginx serving `index.html` is the signal
that the image is alive.
