"""Site traffic from Cloudflare Web Analytics: visits and page loads per configured host, this week and last.

Cloudflare counts what its beacon reports: page loads (``count``) and visits (``sum.visits``). It has no
unique-visitor count, so these rows are visits, never visitors. Its beacon never reaches the household (AdGuard
blocks it) nor anyone else who blocks it (``documentation/site-analytics.md`` in home-server).

**One query per day.** A query over a whole week comes back sampled and unstable: on 2026-12-08 the same blog week
read 60, 77 or 100 depending on the query's shape. One query per 24-hour slice gave the same numbers on every run,
so ``collect_cloudflare`` sends ``2 * lookback_days`` queries, one after another, each slice ending on the report's
end (the same window the Traefik rows count), and sums them. A day whose ``avg.sampleInterval`` is above 1 was
sampled: the week it falls in is marked estimated, and the email says "about".

Only the hosts in ``REPORT_CLOUDFLARE_HOSTS`` are shown, in that order; a configured host with no page loads is a
row of zeros (a beacon that counts nothing is worth seeing). Any failed day fails the whole: a partial week would be a
wrong sum. ``collect_cloudflare`` never raises; it returns ``CloudflareTraffic`` with ``state`` "ok",
"not_configured" or "failed", and ``merge_traffic`` adds its rows to the Traefik ones.
"""

import dataclasses
import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx

from src.config import get_settings, host_names, parse_hosts
from src.report.render import CloudflareState, TrafficData, TrafficSite

logger = logging.getLogger(__name__)

GRAPHQL_URL = "https://api.cloudflare.com/client/v4/graphql"
# Checked against the live API on 2026-12-08 with an Account Analytics Read token (the host filter too).
QUERY = """query Pageloads($a: string!, $s: Time!, $e: Time!, $h: [string!]) {
  viewer {
    accounts(filter: {accountTag: $a}) {
      rumPageloadEventsAdaptiveGroups(limit: 50, filter: {datetime_geq: $s, datetime_lt: $e, requestHost_in: $h}) {
        count sum { visits } avg { sampleInterval } dimensions { requestHost }
      }
    }
  }
}"""
QUERY_TIMEOUT_SECONDS = 15.0
LAST_WEEK, THIS_WEEK = 0, 1


class CloudflareQueryError(Exception):
    """Cloudflare answered something other than the groups the query asks for."""


@dataclass(frozen=True)
class CloudflareTraffic:
    """One collection: its state and, when "ok", one row per configured host."""

    state: CloudflareState
    sites: tuple[TrafficSite, ...] = ()


@dataclass
class _Week:
    visits: int = 0
    page_loads: int = 0
    sampled: bool = False


def day_windows(end: datetime, days: int) -> list[tuple[datetime, datetime]]:
    """``2 * days`` contiguous 24-hour slices, oldest first, the last ending at ``end``: last week, then this week."""
    first = end - timedelta(days=2 * days)
    return [(first + timedelta(days=i), first + timedelta(days=i + 1)) for i in range(2 * days)]


def site_label(host: str, hosts: Sequence[str], names: Mapping[str, str] | None = None) -> str:
    """The row's name: the name the setting gives it (``blog=johnmathews.is``), else the host's first label
    (``www.`` skipped), or the whole host when two hosts would share that label."""
    if names and host in names:
        return names[host]

    def first(name: str) -> str:
        labels = name.split(".")
        return labels[1] if labels[0] == "www" and len(labels) > 2 else labels[0]

    label = first(host)
    return host if sum(1 for other in hosts if first(other) == label) > 1 else label


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise CloudflareQueryError(f"a count of {value!r}")
    return round(value)


def _at(item: object, *path: str) -> object:
    """``item[path[0]][path[1]]...``, or None when a key is missing. Raises when a step is not an object."""
    value = item
    for key in path:
        if value is None:
            return None
        if not isinstance(value, dict):
            raise CloudflareQueryError(f"a group whose {key!r} is not inside an object")
        value = value.get(key)
    return value


def _groups(body: object) -> list[object]:
    """The day's groups from a GraphQL answer. Raises on errors or a shape the query does not produce."""
    if not isinstance(body, dict):
        raise CloudflareQueryError("the answer is not a JSON object")
    errors = body.get("errors")
    if errors:
        first = errors[0] if isinstance(errors, list) and errors else errors
        message = first.get("message") if isinstance(first, dict) else first
        raise CloudflareQueryError(f"GraphQL error: {str(message)[:200]}")
    try:
        accounts = body["data"]["viewer"]["accounts"]
        if not accounts:
            raise CloudflareQueryError("no such account (CLOUDFLARE_ACCOUNT_ID)")
        groups = accounts[0]["rumPageloadEventsAdaptiveGroups"]
    except (KeyError, TypeError, IndexError) as exc:
        raise CloudflareQueryError(f"unexpected answer shape: {type(exc).__name__}") from exc
    if not isinstance(groups, list):
        raise CloudflareQueryError("the groups are not a list")
    return groups


def _why(exc: Exception) -> str:
    """A short reason for the log: never the request, whose headers hold the token."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.HTTPError):
        return type(exc).__name__
    return f"{type(exc).__name__}: {exc}"


async def collect_cloudflare(lookback_days: int, end: datetime | None = None) -> CloudflareTraffic:
    """This week's and last week's visits and page loads per configured host. Never raises."""
    settings = get_settings()
    hosts = parse_hosts(settings.report_cloudflare_hosts)
    names = host_names(settings.report_cloudflare_hosts)
    token, account = settings.cloudflare_analytics_token, settings.cloudflare_account_id
    if not (token and account and hosts):
        return CloudflareTraffic(state="not_configured")

    end = (end or datetime.now(UTC)).replace(second=0, microsecond=0)
    windows = day_windows(end, lookback_days)
    weeks: dict[tuple[int, str], _Week] = {}
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient() as client:
        try:
            # One day at a time: each answer is small, and a failure stops the rest (see the module docstring).
            for index, (start, stop) in enumerate(windows):
                which = THIS_WEEK if index >= lookback_days else LAST_WEEK
                response = await client.post(
                    GRAPHQL_URL,
                    json={
                        "query": QUERY,
                        "variables": {"a": account, "s": _iso(start), "e": _iso(stop), "h": list(hosts)},
                    },
                    headers=headers,
                    timeout=QUERY_TIMEOUT_SECONDS,
                )
                _ = response.raise_for_status()
                for item in _groups(response.json()):
                    host = str(_at(item, "dimensions", "requestHost") or "").lower()
                    if host not in hosts:
                        continue
                    week = weeks.setdefault((which, host), _Week())
                    week.page_loads += _count(_at(item, "count"))
                    week.visits += _count(_at(item, "sum", "visits"))
                    interval = _at(item, "avg", "sampleInterval")
                    week.sampled = week.sampled or (isinstance(interval, int | float) and interval > 1)
        except (httpx.HTTPError, CloudflareQueryError, ValueError) as exc:
            logger.warning(
                "Site traffic: a Cloudflare Web Analytics query failed, its rows are left out: %s", _why(exc)
            )
            return CloudflareTraffic(state="failed")

    sites: list[TrafficSite] = []
    for host in hosts:
        now, last = weeks.get((THIS_WEEK, host), _Week()), weeks.get((LAST_WEEK, host), _Week())
        sites.append(
            TrafficSite(
                site=site_label(host, hosts, names),
                visitors=now.visits,
                page_loads=now.page_loads,
                visitors_last_week=last.visits,
                source="cloudflare",
                estimated=now.sampled,
                last_week_estimated=last.sampled,
            )
        )
    return CloudflareTraffic(state="ok", sites=tuple(sites))


def merge_traffic(traefik: TrafficData | None, cloudflare: CloudflareTraffic) -> TrafficData | None:
    """The Traefik data with the Cloudflare rows after its own; Cloudflare alone when Loki failed; None when neither.

    The totals stay Traefik's (distinct visitors): Cloudflare's visits are another unit and are never added in.
    """
    if traefik is None:
        if cloudflare.state != "ok":
            return None
        return TrafficData(
            sites=cloudflare.sites,
            total_visitors=0,
            total_visitors_last_week=None,
            referrers=[],
            cloudflare="ok",
            traefik_ok=False,
        )
    return dataclasses.replace(traefik, sites=[*traefik.sites, *cloudflare.sites], cloudflare=cloudflare.state)
