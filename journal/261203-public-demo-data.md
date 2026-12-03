# 2026-12-03 — Public demo data: made-up, not redacted

The web UI is getting accounts and a public demo account (the public-demos work, unit W10). The owner asked
whether the demo could show the real homelab redacted, or would need made-up data.

## What was done

- Ran every read-only tool against the live homelab from inside the deployed container: 216 calls, about 11,000
  lines, a day of logs from every service that logged. The samples stayed off the repository.
- Ran a candidate redaction rule set over them (addresses, emails, the domain, secret-shaped values, home paths,
  user fields, request paths), then counted what survived and read the output family by family.
- Wrote the method, results and options up in `docs/public-demo-data.md`.

## What it found

- Rules remove what they target and miss what matters: names inside device, share and SSH key labels, presence carried by
  per-device traffic counters, login names, media titles, chat names, hardware serials, out-of-date image lists.
- Only PBS and the (already public) runbooks came through clean. The Proxmox guest list, node status and tasks
  show topology only; the VM guest configs carry a login name and SSH public keys whose comments name devices.
- The rules also broke ordinary prose ("for a day" read like a user name).

## Decision

The owner chose made-up data from a fixture backend (ADR-0008). The demo account work (W12) builds that backend on
the eval runner's mocked cases; accounts and login (W11) come first.
