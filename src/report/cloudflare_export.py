"""Cloudflare Web Analytics counts into Loki every 3 hours, for the Site visitors dashboard (home-server
``documentation/site-analytics.md``; John, 2026-12-08: "bring cloudflares numbers into grafana ... every 3 hours").

The blog and Parkahead are not served through Traefik, so the dashboard's Traefik queries never see them. This job
writes their Cloudflare counts into Loki, where the dashboard reads them with the same time range as the rest:

- **One line per configured site per finished 3-hour UTC window**, stamped at the window's start, in the stream
  ``{service_name="cloudflare-analytics", site="<row name>"}`` (the email's row names: ``blog``, ``parkahead``), as
  logfmt: ``page_loads=4 visits=3 sampled=false host=johnmathews.is``. A window with no page loads is a line of
  zeros, so a quiet site still shows. ``sampled=true`` when Cloudflare sampled an hour of it.
- **Loki is the watermark.** Each run reads the stream's newest line and exports only the windows after it, so a
  rerun or a restart never pushes a window twice (a second line would double its count). If that read fails the run
  pushes nothing.
- **All or nothing.** Every query runs before the one push; a failed query pushes nothing, because a gap behind the
  watermark would never be filled.
- **Backfill: 6 days.** An empty stream starts 6 days back; Loki refuses lines older than a week
  (``reject_old_samples_max_age``, 168 h by default). The watermark is the whole stream's, so a site added to the
  setting later starts from that run, with no backfill.
- **Visits per hour.** A visit that spans an hour boundary counts in both hours, so the dashboard's visits can read a
  little above the email's for the same week; page loads agree.
- **A window counts once it is 15 minutes old**, to give late beacons time to land. Windows are on UTC boundaries
  (00, 03, ... 21 h), so one GraphQL query per UTC day, grouped by host and hour, covers every window in it.

The schedule is ``CLOUDFLARE_EXPORT_CRON`` in UTC (default ``20 */3 * * *``); ``src/report/scheduler.py`` runs it
only when the token, account, hosts and ``LOKI_URL`` are all set. Run it once by hand with
``python -m src.report.cloudflare_export``.
"""

import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

import httpx

from src.config import get_settings, host_names, parse_hosts, site_label
from src.report.cloudflare import (
    GRAPHQL_URL,
    QUERY_TIMEOUT_SECONDS,
    CloudflareQueryError,
    _at,
    _count,
    _groups,
    _iso,
    _why,
)

logger = logging.getLogger(__name__)

STREAM = "cloudflare-analytics"
WINDOW = timedelta(hours=3)
SETTLE = timedelta(minutes=15)
BACKFILL = timedelta(days=6)
LOKI_TIMEOUT_SECONDS = 15.0
# Checked against the live API on 2026-12-08: datetimeHour is a dimension of the RUM page-load groups.
HOURLY_QUERY = """query PageloadsByHour($a: string!, $s: Time!, $e: Time!, $h: [string!]) {
  viewer {
    accounts(filter: {accountTag: $a}) {
      rumPageloadEventsAdaptiveGroups(limit: 1000, filter: {datetime_geq: $s, datetime_lt: $e, requestHost_in: $h}) {
        count sum { visits } avg { sampleInterval } dimensions { requestHost datetimeHour }
      }
    }
  }
}"""


@dataclass(frozen=True)
class ExportResult:
    """One run: "ok" with the number of windows pushed, "failed" (nothing pushed) or "not_configured"."""

    state: Literal["ok", "failed", "not_configured"]
    windows: int = 0


@dataclass
class _Counts:
    page_loads: int = 0
    visits: int = 0
    sampled: bool = False


def _window_floor(moment: datetime) -> datetime:
    """The start of the 3-hour UTC window holding ``moment``."""
    moment = moment.astimezone(UTC)
    return moment.replace(hour=moment.hour - moment.hour % 3, minute=0, second=0, microsecond=0)


def windows_to_export(last_exported: datetime | None, now: datetime) -> list[datetime]:
    """Start times of the finished windows Loki does not hold yet, oldest first.

    ``last_exported`` is the newest window already in Loki (its line's stamp), None when the stream is empty.
    """
    newest_end = _window_floor(now - SETTLE)
    earliest = _window_floor(now - BACKFILL)
    if earliest < now - BACKFILL:
        earliest += WINDOW
    first = earliest if last_exported is None else max(earliest, _window_floor(last_exported) + WINDOW)
    starts: list[datetime] = []
    while first + WINDOW <= newest_end:
        starts.append(first)
        first += WINDOW
    return starts


async def _last_exported(client: httpx.AsyncClient, loki_url: str, now: datetime) -> datetime | None:
    """The newest line's stamp in the stream over the last week, or None. Raises when Loki cannot answer."""
    end_ns = int(now.timestamp()) * 10**9
    response = await client.get(
        f"{loki_url}/loki/api/v1/query_range",
        params={
            "query": f'{{service_name="{STREAM}"}}',
            "start": str(end_ns - 7 * 86400 * 10**9),
            "end": str(end_ns),
            "direction": "backward",
            "limit": "1",
        },
        timeout=LOKI_TIMEOUT_SECONDS,
    )
    _ = response.raise_for_status()
    stamps = [int(value[0]) for stream in response.json()["data"]["result"] for value in stream["values"]]
    return datetime.fromtimestamp(max(stamps) // 10**9, tz=UTC) if stamps else None


def _days(starts: list[datetime]) -> list[tuple[datetime, datetime]]:
    """One query range per UTC day: from its first window's start to its last window's end."""
    by_day: dict[str, list[datetime]] = defaultdict(list)
    for start in starts:
        by_day[start.strftime("%Y-%m-%d")].append(start)
    return [(day[0], day[-1] + WINDOW) for day in by_day.values()]


async def _collect(
    client: httpx.AsyncClient, token: str, account: str, hosts: list[str], starts: list[datetime]
) -> dict[tuple[datetime, str], _Counts]:
    """Counts per (window start, host) for ``starts``. Raises on any failed query."""
    counts: dict[tuple[datetime, str], _Counts] = defaultdict(_Counts)
    wanted = set(starts)
    for start, stop in _days(starts):
        response = await client.post(
            GRAPHQL_URL,
            json={"query": HOURLY_QUERY, "variables": {"a": account, "s": _iso(start), "e": _iso(stop), "h": hosts}},
            headers={"Authorization": f"Bearer {token}"},
            timeout=QUERY_TIMEOUT_SECONDS,
        )
        _ = response.raise_for_status()
        for item in _groups(response.json()):
            host = str(_at(item, "dimensions", "requestHost") or "").lower()
            hour = _at(item, "dimensions", "datetimeHour")
            if host not in hosts:
                continue
            if not isinstance(hour, str):
                raise CloudflareQueryError("a group without its hour")
            stamp = datetime.fromisoformat(hour.replace("Z", "+00:00"))
            window = _window_floor(stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC))
            if window not in wanted:
                continue
            entry = counts[(window, host)]
            entry.page_loads += _count(_at(item, "count"))
            entry.visits += _count(_at(item, "sum", "visits"))
            interval = _at(item, "avg", "sampleInterval")
            entry.sampled = entry.sampled or (isinstance(interval, int | float) and interval > 1)
    return counts


def push_body(
    counts: dict[tuple[datetime, str], _Counts], hosts: list[str], names: dict[str, str], starts: list[datetime]
) -> dict[str, object]:
    """The Loki push: one stream per site, one line per window, zeros included."""
    streams = []
    for host in hosts:
        values = []
        for start in starts:
            entry = counts.get((start, host), _Counts())
            line = (
                f"page_loads={entry.page_loads} visits={entry.visits} "
                f"sampled={'true' if entry.sampled else 'false'} host={host}"
            )
            values.append([str(int(start.timestamp()) * 10**9), line])
        streams.append({"stream": {"service_name": STREAM, "site": site_label(host, hosts, names)}, "values": values})
    return {"streams": streams}


async def export_cloudflare(now: datetime | None = None) -> ExportResult:
    """Push every finished window Loki does not hold yet.

    An HTTP error, a Cloudflare error or an unexpected answer returns "failed" with nothing pushed; anything else
    raises, and the scheduler's job logs and counts it (``status="error"``).
    """
    settings = get_settings()
    hosts = parse_hosts(settings.report_cloudflare_hosts)
    names = host_names(settings.report_cloudflare_hosts)
    token, account, loki_url = settings.cloudflare_analytics_token, settings.cloudflare_account_id, settings.loki_url
    if not (token and account and hosts and loki_url):
        return ExportResult(state="not_configured")

    now = now or datetime.now(UTC)
    async with httpx.AsyncClient() as client:
        try:
            last = await _last_exported(client, loki_url, now)
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            logger.warning("Cloudflare export: could not read the newest line in Loki, nothing pushed: %s", _why(exc))
            return ExportResult(state="failed")
        starts = windows_to_export(last, now)
        if not starts:
            return ExportResult(state="ok")
        try:
            counts = await _collect(client, token, account, hosts, starts)
            response = await client.post(
                f"{loki_url}/loki/api/v1/push",
                json=push_body(counts, hosts, names, starts),
                timeout=LOKI_TIMEOUT_SECONDS,
            )
            _ = response.raise_for_status()
        except (httpx.HTTPError, CloudflareQueryError, ValueError) as exc:
            logger.warning("Cloudflare export: %d window(s) not pushed: %s", len(starts), _why(exc))
            return ExportResult(state="failed")
    logger.info("Cloudflare export: pushed %d window(s) for %d site(s)", len(starts), len(hosts))
    return ExportResult(state="ok", windows=len(starts))


if __name__ == "__main__":  # pragma: no cover - a manual run on the host
    logging.basicConfig(level=logging.INFO)
    print(asyncio.run(export_cloudflare()))
