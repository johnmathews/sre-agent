# 2026-12-08 — The weekly email, reworked (JOH-28)

John: "Let's improve the SRE weekly email. The existing content and formatting needs a rework anyway. It's too
verbose and I never read it." Engineering-team run `manual-20261208T082027Z`, scope full.

## What changed

- **Layout A** (mockup `docs/mockups/261208-weekly-email/`, John's pick): a status board, then up to three
  "needs you" items from one small Claude call (rules when it fails), then log errors, backups, every app's
  Claude cost (the LLM gateway's `llm_gateway_cost_usd_total`) and site traffic. One view model renders both the
  HTML (inline styles only: Gmail drops `<style>`) and the plain-text body. `make report-preview` writes both to
  files and sends nothing.
- **Log errors say whether each issue is still happening** (mockup round 2, option C). John: "the most important
  thing for me to know is if an issue is ongoing or if its resolved." Top 5 by count, each with a 7-day strip in
  6-hour blocks and a status: stopped (no error in 24 h), or still happening, red when new, up more than 50% or
  constant. Only red services can become "needs you" items. One hourly Loki range query, asked on whole hours so
  the stamps land on clock hours whether or not Loki aligns its steps.
- **Site traffic** from the Traefik log (the Site visitors dashboard's own queries), each site split into home and
  outside (`REPORT_TRAFFIC_HOME_IPS`), outside visitors by country (`iptocc`, a registry database inside the wheel,
  no network), and the blog and Parkahead from Cloudflare Web Analytics with their own read-only token.

## Decisions and why

- **The cron names its day.** APScheduler's `from_crontab` counts weekdays from Monday = 0, so `0 20 * * 1` fired
  on Tuesday; production now says `tue` (home-server `.env.j2`), matching what John already received.
- **Cloudflare is queried one day at a time.** A query over a whole week comes back sampled (`sampleInterval` 10)
  and gave 60, 77 and 100 for the same blog week depending on its shape; fourteen one-day queries gave identical
  answers twice. A figure built from a sampled day reads "about".
- **Home is counted, not dropped** (John: "it would be useful to be able to quantify that"). Cloudflare's numbers
  are outside-only by construction: AdGuard blocks the beacon at home.
- **Who is signed in, and connector use by person and client, is split off** to JOH-29 (John: "Split it"): most
  apps do not log it yet. claude.ai connector calls come from Anthropic's addresses, so their location is unknowable.

## Found on the way

- Parkahead's Web Analytics site had been switched to Disable by an API call that meant "injection off", so its
  beacon answered 404 and nothing was counted. Fixed in the dashboard ("Enable with JS Snippet installation"); the
  recipe in home-server `documentation/site-analytics.md` is corrected.
- Visitors to journal and library through the tunnel reach Traefik with the cloudflared container's LAN address,
  so they count as one "unknown" visitor. Not fixed here.

## Later the same day

- **Correction: the tunnel finding above was wrong.** The only journal and library page loads from the cloudflared
  LXC's address in the week were three `curl` checks at 23:47 CET on 12-07, run by hand during the move behind
  Traefik, and the page-load pipeline drops `curl` user agents. Real tunnel visits log the visitor's own address.
- **Every schedule now reads weekday numbers as cron does** (311353b, live 14:48 CET). The image digest's default
  `0 10 * * 1,4` had fired on Tuesday and Friday (Loki: Tue 1, Fri 4, Tue 8 Dec) for the same reason the report's cron
  did. `cron_trigger` in `src/report/scheduler.py` writes day numbers as names before APScheduler reads them, and the
  default is now `mon,thu`. Next digest: Thu 10 Dec 10:00.
- **The blog row counted the wrong site.** `python-blog.johnmathews.is`, which W4 was pointed at, is the 2022 blog in
  Google Cloud Storage that John keeps as a time capsule; the live blog is `johnmathews.is` on Vercel. The setting now
  takes a row name (`blog=johnmathews.is`), and Cloudflare has recorded no `johnmathews.is` page load since September
  (home-server `site-analytics.md`, open).
- **Cloudflare counts into Loki every 3 hours** (John: "bring cloudflares numbers into grafana ... every 3 hours";
  `src/report/cloudflare_export.py`). Loki rather than Prometheus: the dashboard counts over any range with
  `sum_over_time(... | unwrap ...)`, where sparse Prometheus counters would need `increase()`, which extrapolates
  wrongly on them. The stream's newest line is the watermark, so nothing is pushed twice.
