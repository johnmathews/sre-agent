"""Site traffic for the weekly email: visitors and page loads per site from the Traefik access log in Loki.

The counting is home-server's (``documentation/site-analytics.md``): Alloy labels each page load in Traefik's access
log ``analytics="page"``, and the Site visitors dashboard in Grafana parses those lines, drops bots and monitors by
user agent, and leaves out the IPs in its "Leave out IPs" box. This module sends the dashboard's own expressions
(``PAGE_LOAD_PIPELINE``, pinned by ``tests/test_report_traffic.py``), so the email's numbers equal the dashboard's
over the same seven days.

A visitor is a distinct IP address. Every query is an instant query at the report's end over ``[<days>d]``; last
week's are the same with ``offset <days>d``. Only the labelled stream is ever read: scanning every Traefik line for
30 days OOM-killed Loki on 2026-12-07, so the six queries also run one after another, never together.

``collect_traffic`` returns ``TrafficData`` (the contract in ``src/report/render.py``), or ``None`` when Loki is not
configured or any of this week's queries fails. When only last week's fail, this week is shown without changes.
"""

import logging
import math
from collections.abc import Mapping
from datetime import UTC, datetime

import httpx

from src.config import get_settings
from src.report.render import Referrer, TrafficData, TrafficSite

logger = logging.getLogger(__name__)

STREAM_SELECTOR = '{service_name="traefik", analytics="page"}'
# Copied verbatim from the Site visitors dashboard (home-server roles/infra_vm/files/grafana/dashboards/
# site-visitors.json): the line parse and the bot and monitor filter. Change it only together with the dashboard.
PAGE_LOAD_PIPELINE = (
    r"""| regexp `^(?P<ip>[^ ,]+)\S* - \S+ \[[^\]]+\] "(?P<method>[A-Z]+) (?P<path>[^ "]+)[^"]*" (?P<status>\d+) \S+ """
    r""""(?:https?://(?P<ref_host>[^/"]+)[^"]*|[^"]*)" "(?P<ua>[^"]*)" \d+ "(?P<site>[a-z]+)(?:-[a-z]+)?@file"` """
    r"""| ua!~"(?i)(^-?$|bot|crawl|spider|slurp|curl|wget|python|go-http|httpx|axios|node-fetch|undici|okhttp|"""
    r"""java/|libwww|scrapy|headless|lighthouse|monitor|uptime|blackbox|gatus|prometheus|grafana|preview|"""
    r"""facebookexternalhit|whatsapp|telegram|slack|discord|embedly|claude|anthropic|openai|chatgpt|gptbot|zgrab|"""
    r'masscan|nuclei|censys|expanse|site-analytics-check)"'
)
QUERY_TIMEOUT_SECONDS = 30.0
TOP_REFERRERS = 4
APPS_PAGE_LABEL = "apps page"


class TrafficQueryError(Exception):
    """Loki answered something other than a vector of finite numbers."""


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------


def page_loads(exclude_ips: str, extra: str = "") -> str:
    """The page-load lines that count: the labelled stream, parsed, without bots and the excluded IPs."""
    out = f"{STREAM_SELECTOR} {PAGE_LOAD_PIPELINE}"
    if exclude_ips:
        out += f" | ip!~`^(?:{exclude_ips})$`"
    return out + extra


def _range(days: int, offset_days: int) -> str:
    return f"[{days}d]" + (f" offset {offset_days}d" if offset_days else "")


def visitors_by_site_query(days: int, exclude_ips: str, offset_days: int = 0) -> str:
    """Distinct IPs per site (the dashboard's "By site" visitors)."""
    return (
        f"count by (site) (sum by (site, ip) (count_over_time({page_loads(exclude_ips)} {_range(days, offset_days)})))"
    )


def page_loads_by_site_query(days: int, exclude_ips: str, offset_days: int = 0) -> str:
    """Page loads per site (the dashboard's "By site" page loads)."""
    return f"sum by (site) (count_over_time({page_loads(exclude_ips)} {_range(days, offset_days)}))"


def total_visitors_query(days: int, exclude_ips: str, offset_days: int = 0) -> str:
    """Distinct IPs across every site (the dashboard's "Visitors"): one IP on two sites counts once."""
    return f"count(sum by (ip) (count_over_time({page_loads(exclude_ips)} {_range(days, offset_days)})))"


def referrers_query(days: int, exclude_ips: str) -> str:
    """Distinct IPs per Referer host, page loads without a Referer left out."""
    lines = page_loads(exclude_ips, ' | ref_host!=""')
    return f"count by (ref_host) (sum by (ref_host, ip) (count_over_time({lines} {_range(days, 0)})))"


# ---------------------------------------------------------------------------
# Loki
# ---------------------------------------------------------------------------


async def _vector(client: httpx.AsyncClient, loki_url: str, query: str, end_ns: int) -> dict[str, int]:
    """Run one instant query; return {value of the one grouping label (or ""): count}. Raises on anything odd."""
    response = await client.get(
        f"{loki_url}/loki/api/v1/query",
        params={"query": query, "time": str(end_ns)},
        timeout=QUERY_TIMEOUT_SECONDS,
    )
    _ = response.raise_for_status()
    body = response.json()
    if not isinstance(body, dict) or body.get("status") != "success":
        raise TrafficQueryError(f"Loki answered status {body.get('status') if isinstance(body, dict) else body!r}")
    data = body.get("data")
    if not isinstance(data, dict) or data.get("resultType") != "vector" or not isinstance(data.get("result"), list):
        raise TrafficQueryError("Loki did not answer a vector")
    out: dict[str, int] = {}
    for sample in data["result"]:
        metric = sample.get("metric", {}) if isinstance(sample, dict) else {}
        value = sample.get("value") if isinstance(sample, dict) else None
        if not isinstance(metric, dict) or not isinstance(value, list) or len(value) < 2:
            raise TrafficQueryError("a sample without a metric or a value")
        number = float(value[1])
        if not math.isfinite(number):
            raise TrafficQueryError(f"a sample of {value[1]!r}")
        key = str(next(iter(metric.values()), ""))
        out[key] = out.get(key, 0) + round(number)
    return out


def _why(exc: Exception) -> str:
    """A short reason for the log: the status code, not the URL (which holds the whole query)."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return f"{type(exc).__name__}: {exc}" if not isinstance(exc, httpx.HTTPError) else type(exc).__name__


# ---------------------------------------------------------------------------
# Building TrafficData
# ---------------------------------------------------------------------------


def label_referrers(counts: Mapping[str, int], *, apps_page_host: str) -> list[Referrer]:
    """The top ``TOP_REFERRERS`` hosts by visitors, then by name.

    With ``apps_page_host`` set, that host reads "apps page" and the other hosts of its domain (one site referring
    to itself, or to another of John's sites) are left out, as the dashboard leaves them out. Without it, hosts are
    shown as they are.
    """
    parent = apps_page_host.split(".", 1)[1] if "." in apps_page_host else ""
    kept: list[Referrer] = []
    for host, count in counts.items():
        if not host:
            continue
        if apps_page_host and host == apps_page_host:
            kept.append(Referrer(APPS_PAGE_LABEL, count))
        elif parent and host.endswith(f".{parent}"):
            continue
        else:
            kept.append(Referrer(host, count))
    kept.sort(key=lambda r: (-r.count, r.host))
    return kept[:TOP_REFERRERS]


def build_traffic(
    *,
    visitors: Mapping[str, int],
    page_loads_by_site: Mapping[str, int],
    total: Mapping[str, int],
    referrers: Mapping[str, int],
    last_visitors: Mapping[str, int] | None,
    last_total: Mapping[str, int] | None,
    apps_page_host: str,
    home_excluded: bool,
) -> TrafficData:
    """Combine the query results. A site seen only last week stays, with 0 this week; one seen only this week is new
    (``visitors_last_week=None``). Without last week's results, every ``visitors_last_week`` and the total are None."""
    names = set(visitors) | set(page_loads_by_site) | set(last_visitors or {})
    names.discard("")
    sites = [
        TrafficSite(
            site=name,
            visitors=visitors.get(name, 0),
            page_loads=page_loads_by_site.get(name, 0),
            visitors_last_week=(last_visitors or {}).get(name),
            source="traefik",
        )
        for name in names
    ]
    sites.sort(key=lambda s: (-s.visitors, -s.page_loads, s.site))
    return TrafficData(
        sites=sites,
        total_visitors=sum(total.values()),
        total_visitors_last_week=sum(last_total.values()) if last_total is not None else None,
        referrers=label_referrers(referrers, apps_page_host=apps_page_host),
        home_excluded=home_excluded,
    )


async def collect_traffic(lookback_days: int, end: datetime | None = None) -> TrafficData | None:
    """This week's and last week's traffic per site from Loki, or None when Loki is missing or this week fails."""
    settings = get_settings()
    if not settings.loki_url:
        return None
    exclude = settings.report_traffic_exclude_ips
    end_ns = int((end or datetime.now(UTC)).timestamp() * 1e9)
    days = lookback_days

    async with httpx.AsyncClient() as client:
        try:
            # One query at a time (Loki's memory, see the module docstring).
            visitors = await _vector(client, settings.loki_url, visitors_by_site_query(days, exclude), end_ns)
            loads = await _vector(client, settings.loki_url, page_loads_by_site_query(days, exclude), end_ns)
            total = await _vector(client, settings.loki_url, total_visitors_query(days, exclude), end_ns)
            referrers = await _vector(client, settings.loki_url, referrers_query(days, exclude), end_ns)
        except (httpx.HTTPError, TrafficQueryError, ValueError) as exc:
            logger.warning("Site traffic: a Loki query failed, the section shows no data: %s", _why(exc))
            return None
        last_visitors: dict[str, int] | None
        last_total: dict[str, int] | None
        try:
            last_visitors = await _vector(
                client, settings.loki_url, visitors_by_site_query(days, exclude, offset_days=days), end_ns
            )
            last_total = await _vector(
                client, settings.loki_url, total_visitors_query(days, exclude, offset_days=days), end_ns
            )
        except (httpx.HTTPError, TrafficQueryError, ValueError) as exc:
            logger.warning("Site traffic: last week's Loki query failed, no comparison: %s", _why(exc))
            last_visitors, last_total = None, None

    return build_traffic(
        visitors=visitors,
        page_loads_by_site=loads,
        total=total,
        referrers=referrers,
        last_visitors=last_visitors,
        last_total=last_total,
        apps_page_host=settings.report_traffic_apps_page_host,
        home_excluded=bool(exclude),
    )
