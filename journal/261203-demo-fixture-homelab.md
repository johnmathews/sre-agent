# The public demo's fixture homelab

The second part of the public demo (lane unit W12b): the made-up homelab the demo answers from, and the demo's own
system prompt. Details: [docs/demo.md](../docs/demo.md), "The fixture homelab".

## Decisions

- **A real Prometheus and Loki, fed made-up data (the owner's call, 2026-12-03).** The demo's Prometheus and Loki
  tools take queries the model writes, so canned answers would give wrong numbers on anything but the composite
  tools' fixed queries. The other options were one stub with canned answers, or a home-made PromQL subset. The cost
  is three containers instead of one: the fixture server, a demo Prometheus and a demo Loki. Proxmox, PBS and
  Grafana stay a Python stub, since their tools call fixed endpoints.
- **One host for the agent.** The fixture server also passes GET requests for a short list of read-only Prometheus
  and Loki paths. So W12a's outbound guard keeps one allowed host, and the agent never learns another address. No
  writes, no admin paths, no `..`.
- **Incidents on a schedule, not a story.** The first draft anchored incidents to "now" ("started two hours ago").
  That breaks once Prometheus stores history, because every past scrape would have seen a different "now". So every
  value is a function of the clock and every incident repeats:
  - `immich-server` dies every three hours at hh:37;
  - the `immich` backup fails every night;
  - the disks follow a daily cycle.

  History and live answers then agree whenever they are compared.
- **Backfill on first start.** Without history the headline answers were empty for a day: restarts in 24h, disk
  transitions over a week, even the node CPU rate in the first five minutes. The fixture serves two days of
  OpenMetrics (a week for disk states, about 600k lines and 3 MB of TSDB). The demo Prometheus loads it with
  `promtool tsdb create-blocks-from openmetrics` before it starts, once per volume. I checked by hand that
  `promtool` accepts lines ordered by time step, not grouped by metric.
- **One list of targets.** `targets.py` holds the scrape targets. `demo/prometheus.yml` is generated from it (a test
  keeps them equal), and the backfill adds the same target labels. Live series and backfilled series are therefore
  the same series.
- **Labels from the tools, not from memory.** A research pass mapped every demo tool's data contract before the
  fixture was written. It found:
  - `proxmox_node_status` asks Prometheus for `hostname="proxmox"`;
  - the container exporter's job must be named `container-status`;
  - PBS `last-backup` must be an integer;
  - a dashboard name like "network" looks like a UID and needs a 404 to fall back to search.
- **TrueNAS stays refused.** Its tools refuse plain http before sending a key, and adding TLS inside the demo network
  for a placeholder key isn't worth it. `hdd_power_status` works without it.
- **The demo's own prompt.** The production prompt names real hosts, metrics and tools the demo lacks: MikroTik,
  UPS, AdGuard, runbooks, memory, TrueNAS. `demo_system_prompt.md` describes only the scenario and the demo's
  tools. Tests check it names every guest and container of the scenario, and every demo tool. They also check it
  names no tool outside the demo and none of a list of production-only terms. The earlier one-paragraph preface is
  gone.
- **Status lines in the demo.** The coordinator found that the stream's progress line showed the first line of the
  model's text, which could carry an API error. In a demo request it is now a fixed "Working on it...".

## Verified

- Live: the three containers from `demo/docker-compose.yml`, rebuilt from empty volumes, with
  `scripts/demo_check.py` running all 23 demo tools in demo mode. None failed. The answers tell one consistent
  story:
  - `immich-server` shows 8 restarts in 24h;
  - service_health says DEGRADED with the Gatus dip and the alerts;
  - `loki_correlate_changes` shows the heap warnings, then the FATAL line, then oom, die (exit 137) and start;
  - both Proxmox and PBS report the failed backup;
  - the disks show 12 transitions over the day.
- Tests: `tests/test_demo_fixture.py` (49) plus the prompt tests. I wrote the fixture against the live stack before
  the tests, so instead of red-first tests there are mutation checks. Each of eight faults broke at least one test:
  - an open proxy allowlist;
  - a dropped `..` check;
  - a wrong job name;
  - backfill without target labels;
  - a down exporter that answers;
  - no OOM kill logged;
  - a backup that succeeds;
  - the fixture importing production settings.

## Review round 1

The coordinator's review asked for two changes, both done:

- **Query limits.** A visitor's question becomes the model's query, and the default Prometheus allows 50 million
  samples in a container capped at 256 MB. The fixture's proxy now refuses ranges over 8 days, more than 11,000
  points or 1,000 log lines, with a message the model can act on, waits at most 12 seconds and drops replies over
  4 MB. The demo Prometheus and Loki have query limits of their own, and every container has memory, CPU and
  process limits and restarts on failure.
- **An internal network.** The three services share one Docker network marked `internal`, with no published ports
  and no route out. The local check now runs as a one-shot compose service inside that network.

It also suggested keeping `/backfill` out of the agent's reach. The fixture now serves two ports: the agent's (8090)
and the one the demo Prometheus scrapes (8091), which the outbound guard refuses because the port differs. Two
other suggestions were changed rather than taken: `api/v1/targets` stays, because `scrape_targets` reads it, and
"gatus" stays in the prompt, because the demo's Gatus metrics feed `service_health`. The banned-terms test gained
real-setup names instead: nanoclaw, tailscale, cloudflared (the demo's `infra` now runs syncthing), unbound,
key-server. Mutation checks: each of twelve faults in the new limits, the port split and the compose shape failed a
test.

## Next

- W12c: the web UI's "Try the demo", the nginx allowlist entry for `/auth/demo`, and a CSP.
- W12d: the infra lines for lane edge. These are the three services on an internal network shared only with
  sre-agent, with no published ports, the same limits as `demo/docker-compose.yml`, the `DEMO_*` settings, and the
  fixture name resolving only to the fixture.
