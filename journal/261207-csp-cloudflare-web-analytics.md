# The web UI's CSP admits Cloudflare Web Analytics

Cloudflare Web Analytics injects its beacon (`https://static.cloudflareinsights.com/beacon.min.js`) into the UI's
pages at Cloudflare's edge, and the UI's Content-Security-Policy (`script-src 'self'`) refused it. Details:
[docs/web/deployment.md](../docs/web/deployment.md), "Content-Security-Policy".

## Decisions

- **`script-src 'self' https://static.cloudflareinsights.com`**, in both UI locations of
  `web/docker/nginx.conf.template` (`/` and `/assets/`). Every other directive is unchanged.
- **`connect-src` stays `'self'`.** The edge-injected beacon reports to the site's own `/cdn-cgi/rum`.
- **The Upgrade Advisor's approval pages are not changed.** They are served by the API (`src/api/upgrades.py`)
  under their own strict policy (`default-src 'none'`, a hashed `script-src`). If the edge injects the beacon there
  too, the browser refuses it and those pages are not counted; they are one-off approval links, so that is the
  intended trade.

## Tests

`tests/test_web_nginx.py` pins `script-src` to exactly `'self'` plus the Cloudflare origin, in both locations.
