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

## Evening: the first email, and John's six changes

The first new email went out at 20:00 CET and was archived (one row in `reports`). John read it and asked for six
changes; all are in this branch:

1. The board's "Needs you" row repeated the title: gone. The board now runs green, grey, red.
2. Log errors lost the reason beside "Still happening" (new, up 214%, usual level). Red still marks the ones that are
   new, rising or constant, so the colour keeps its meaning.
3. The strip key and the "+ 36 more services ... Biggest drop" line are gone.
4. Site traffic lost the "vs last" column, the "1 home" count, "Outside home" and "Came from". The collectors still
   read them and the archive keeps them; the email does not show them.
5. "Also: 12 image updates pending, in Monday's advisor digest." was hidden at the bottom, and wrong: it counted
   Grafana's image alerts (12), while the container-status exporter had 16 outdated containers, and the advisor
   reviews only 8 containers, 4 of them among the outdated. A new Image updates section after Needs you lists what to
   upgrade by hand per host and what the advisor deploys itself, with its verdict (`src/report/updates.py`).
6. Backups became Data storage: backup freshness, then how full each disk is: the NAS pools from TrueNAS, the Proxmox
   guest storage from Proxmox, the PBS datastore (`src/report/storage.py`). Red above 85%. A full disk and an update
   waiting for John's approval are new needs-you rules.

**Parkahead showed 0 in tonight's email** although Cloudflare had 13 page loads for the week. Five reruns of the same
collection for the same window (ending 19:00 UTC) inside the container all returned 7 visits / 14 page loads, and the
20:00 run logged no failure. Not reproduced. The collector now logs its per-site totals on every run, so the next odd number can be
checked against Cloudflare.

The preview was rendered from live data inside the running container with this branch's code in `/tmp/preview`,
reusing tonight's needs-you items: nothing sent, archived or deployed, no Claude call.

## Late evening: a shorter title, spindowns and power

The second email went out at 22:10 CET with the six changes. John's next three:

- The title and subject say just "3 things" (`[SRE] Week 50: 3 things`); "need you" was dropped. Zero still reads
  "Nothing needs you", because "Nothing" alone does not say what is counted.
- **Disk spindowns**, per NAS hard disk, a day on average, coloured like Grafana's "Total Spindowns" table. That table
  colours its 1-day column on 0-20 and its 7-day column on 0-140, the same 20 a day, so the email uses one 0-20 scale
  for the daily average. The exporter labels every disk `pool="none"`, so the names come from TrueNAS `disk.query`
  (pool and serial, joined on the WWN). First week: backup 2.4 a day per disk, tank 4.3, all green.
- **Power**, the tech shelf's average over the week, coloured by the "Tech Shelf Power" panel's thresholds. That panel
  has no colour from 80 W ("transparent"), so neither does the email: a week above 80 W gets no warning colour. First
  week: 77.4 W (yellow), 13.0 kWh.

Neither has a board row: John asked for sections, and neither has an obvious "act on it" line.

The push security review of the six changes found two real bugs, fixed in c841705: the report read only the advisor's
first 50 verdicts (through the `upgrade_status` tool's helper), and read a Proxmox `active`/`shared` flag sent as a
JSON boolean as 0. Its third finding, an unknown verdict shown as "held", cannot happen: `VerdictRecord.verdict` is a
pydantic `Literal`.

John trimmed both on the preview: Disk spindowns shows the pool and the coloured daily figure only (no serials, no
weekly total), Power the coloured average only (no "on average", no kWh).

## Night: storage order, resolved or unresolved, pills and make commands

John's next round, on the email with spindowns and power:

- **Data storage** lists the disks fullest first.
- **Log errors** says "Resolved" or "Unresolved" and nothing else; the only decision the section leads to is whether
  to look into it. Resolved means no error in the last 24 h: the errors stopped, which is not the same as fixed. The
  red/grey colour stays on Unresolved (red: new, rising or constant). The board counts every unresolved service and is
  red when any is red.
- **Image updates**: the count on its own emphasised line, every container a pill, and under each group the `make`
  target that upgrades it. The mapping lives in home-server (`infra_vm_sre_report_upgrade_commands`, rendered into
  `REPORT_UPGRADE_COMMANDS`), next to the makefile it names, so sre-agent holds no homelab target names. On the first
  email 7 of the 12 by-hand containers have a target (`media-stack-upgrade`, `journal-upgrade`); atuin_database,
  fitness-mail-proxy, iperf3, portainer and onecli-postgres-1 have none and say "no make target".

## Midnight: colour in Image updates, status beside the name

On the 23:48 email John found Image updates all grey. Now each host is a dark subheading with its `make` command on the
same line, and each pill is coloured by the update's size: green minor, orange major (his convention). Five of the 16
outdated containers report no version (onecli-postgres-1, atuin_database, portainer, blackbox_exporter, and iperf3's
running one), so "minor" cannot be claimed for them: they get a white pill, and a three-swatch key explains the colours.
A same-tag rebuild (`latest` to `latest`, `24.04`) counts as minor. In Log errors the status sits beside the service's
name and the count follows the strip directly, closing the gap the right-aligned count column left.

On 2026-12-09 John had the colour key under the pills removed, and "16 containers have a newer image" brought down
to the size of "To upgrade by hand".
