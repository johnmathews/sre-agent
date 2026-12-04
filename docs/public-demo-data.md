# Public demo data: real network redacted, or made-up

> Purpose
>
> Can a public demo account run the agent against the real homelab with its output redacted, or does it need
> made-up data? This doc records the test that answers it (2026-12-03), what each tool group's output still
> carries after redaction, and the options with what each one shows a visitor and what it costs. Section 5 records
> the owner's choice.

## 1. Answer

Redaction by rule does not make the real output safe to show strangers. Five of the nine sampled tool groups
still carried personal or household data after the rules ran, and two more are off by design (section 3). What
survives is the kind of data a regex cannot recognise: people's names inside device, share and SSH key labels,
household activity carried by the numbers rather than the strings, and free text in logs.

Recommendation: option A, made-up data served by a fixture backend, for every tool the demo account can call
(section 4).

## 2. Method

1. **Sample.** Every read-only tool ran once or more against the live homelab, from inside the deployed agent's
   container, with the arguments the agent typically uses: 216 calls, about 11,000 lines of output. Loki gave a
   day of logs, up to 100 lines, from each of the 93 services that logged that day. Every Proxmox guest's config
   was read. The samples stayed on the operator's machine, outside the repository.
2. **Redact.** A candidate rule set ran over every sample: IP addresses, MAC addresses, email addresses, the
   homelab's own domain, secret-shaped `key=value` pairs and long hex strings, home directory paths, `user=` and
   `for <name>` fields, and request paths.
3. **Count what slips through.** Each redacted line was checked for the classes no rule targets: personal names,
   devices in the home, hardware serials, per-device traffic, media titles, chat and agent names, raw user agents.
   Lines were also read by eye, group by group.

A runtime sample answers the question because the risk lives in the data, not the code: the tools pass upstream
output through, so only real output shows what a visitor would see.

## 3. Result by tool group

| Tool group | What remains after the rules | Verdict |
| --- | --- | --- |
| Prometheus, free PromQL | The router exporter's labels name household members' devices and home appliances; per-device Wi-Fi byte counters show who is home and when | Unsafe |
| Container and upgrade status | Every host's containers, image versions, and which images are out of date. The verdict rests on the listing itself, which is the purpose of these tools, not on a count | Unsafe for strangers |
| Loki | Login account names in sshd, sudo, Navidrome and other services; media titles; chat-assistant group and channel names; raw request paths and user agents, which outside parties write | Unsafe |
| TrueNAS | Share names built from people's names, disk serial numbers | Unsafe |
| Proxmox guest configs | VM configs carry the cloud-init login name and SSH public keys, whose comments name people's devices; every config also shows mounts and device passthrough | Unsafe |
| Proxmox guest list, node status, tasks | Guest names, sizes, kernel versions, task history: the topology, nothing personal | Topology only |
| Grafana alerts and rules | Alert text is generic, but alert labels repeat whatever the failing groups carry | Inherits the above |
| PBS | Backup groups, counts and times | Safe |
| Runbook search | Text from `runbooks/`, which was public in this repository at the time. The demo refuses this tool, and since 2026-12-05 the homelab runbooks are private (#39) | Nothing beyond the public repo |
| Documentation MCP | Not sampled. It indexes journals and notes from many repositories, and `reindex` writes | Off by design |
| Conversations, memory | Other users' questions and answers | Off by design |

The rules also damaged ordinary text: about 110 lines of log and alert prose lost words to the `for <name>`
rule, which cannot tell "for alice" from "for a day".

## 4. Options

| | A. Made-up data | B. Hybrid | C. Real, redacted | D. Replay |
| --- | --- | --- | --- | --- |
| A visitor sees | A coherent fictional homelab: guests, metrics, logs, alerts, a backup that failed | Real backups, guest list and host metrics; everything else, guest configs included, made up | The real homelab with addresses masked | Curated past conversations, replayed |
| Still leaks | Nothing real | Topology, uptime and backup times; whatever a new exporter adds later | Names, presence, media and chat activity, versions (section 3) | Nothing, if the curation holds |
| Prompt injection from tool output | None: the fixtures are written by the project | Low: no logs reach the model | High: logs carry text outsiders write | None |
| Effort | L: a fixture backend behind the same HTTP clients, built out of the eval runner's mocked cases, timestamps moved to "now" | L, plus a review whenever a tool or exporter changes | M to build, unbounded to keep safe | S |
| Interactive | Yes | Yes | Yes | No |

- **A** is the recommendation. The demo shows how the agent reasons and which tools it reaches for, and none of
  that depends on the data being real. The eval runner (`src/eval/runner.py`) already builds fake settings and
  mocked HTTP for 30 cases, so the fixture format exists.
- **B** keeps the groups that passed and replaces the rest. The real part is small (backups, the Proxmox guest
  list, host CPU and memory; guest configs stay made up), and every new tool or exporter needs its own review
  before the demo may call it.
- **C** is ruled out by section 3.
- **D** is the cheapest and could ship first, but it does not show the agent working.

Whichever option is chosen, the demo account never gets the documentation MCP, conversations of other accounts,
memory, `/report` or the Upgrade Advisor.

## 5. Decision

Option A, made-up data, chosen by the owner on 2026-12-03 and recorded in
[ADR-0008](adr/0008-the-public-demo-runs-on-made-up-data.md).
