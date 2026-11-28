# 2026-11-28 — Quieter upgrade notifications

John got an Upgrade Advisor email every morning, 16 of 21 with nothing to act on, and near-daily Pushover pushes
from three Grafana image rules. He asked for one weekly digest only when there is something to do, plus urgent
emails; short cards per app; image pushes at most every 3 days; and every SRE agent email and push to say what sent
it, with `[SRE]` in email subjects. The run's evaluation and plan live in home-server's
`.engineering-team/runs/manual-20261128T092820Z/` (not tracked).

## Decisions

- **Review daily, send rarely.** The 07:00 run stays daily: it records first-seen times for the 72 h gate and
  verifies deploys. Only sending changed: a Monday digest when something needs a decision
  (`UPGRADE_ADVISOR_DIGEST_WEEKDAY`), an urgent email for a new security fix, nothing otherwise.
- **Reuse a review for an unchanged candidate.** Each daily run used to save a new verdict, and a newer verdict
  supersedes older approve links, so a weekly link would have died the next morning. A review under 7 days old is
  reused; one re-reviewed to the same verdict is updated in place; failed reviews are never reused. Links last
  8 days (`UPGRADE_ADVISOR_BATCH_TTL_HOURS`).
- **Security = model flag or a CVE/GHSA id.** The model's `security` flag alone is too soft; any CVE or GHSA id in a
  link or change also counts.
- **`notified_at` backfilled from batch times**, so the first run after deploy did not re-send traefik's pending
  11-28 verdict as "urgent".
- **Image digest in the SRE agent, not Grafana's timer.** A 72 h `group_interval` would anchor its ticks to
  Grafana's last restart, and quiet hours (22:00–09:00) could mute every one of them. The SRE agent reads the
  three rules through Grafana's rules API (not the alerts API, which reports muted alerts as suppressed) and pushes
  Mondays and Thursdays at 10:00 when the set changed or a week passed. Grafana's own delivery is muted with an
  `always` mute timing (home-server `grafana-alerting.md` note 6). Advised images (open-webui, navidrome) are left
  out: the advisor covers them.
- **Provenance in one place.** `src/provenance.py` holds the wording; `send_report_email` adds the `[SRE]` subject
  prefix and the "SRE agent" From name, so no email can skip it.

## Follow-ups

- `sre_assistant_upgrade_verdicts_total` now counts reused verdicts too, so it no longer counts saved rows.
- Unticking items while approving others still declines them for good (pre-existing).
