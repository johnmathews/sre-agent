"""Weekly reliability report: collectors and orchestration.

Queries Prometheus, Grafana, Loki and PBS directly, not through the LangChain agent (site traffic comes from
``src/report/traffic.py`` and ``src/report/cloudflare.py``), then makes one LLM call that writes the "Needs you"
list: at most three items, as JSON.
Every number in the email comes from the collected data; when the LLM fails or answers garbage, fixed rules write the
list instead. ``src/report/render.py`` builds the view model and both email bodies. Each collector is independent and
wrapped so a partial report is always produced.
"""

import asyncio
import dataclasses
import json
import logging
import math
import re
import ssl
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, NamedTuple, NotRequired, TypedDict, cast

import httpx
from langchain_core.messages import HumanMessage, SystemMessage

from src.agent.llm import _is_oauth_token, _is_retryable_llm_error, create_llm
from src.config import get_settings
from src.report.cloudflare import CloudflareTraffic, collect_cloudflare, merge_traffic
from src.report.hardware import PowerData, SpindownData, collect_power, collect_spindowns
from src.report.render import (
    DATASTORE_FULL_PERCENT,
    DEGRADED_AVAILABILITY,
    DISK_FULL_PERCENT,
    MAX_NEEDS_YOU,
    MIN_APP_COST_USD,
    NEEDS_YOU_AVAILABILITY,
    REPORT_SENT_BY,
    TOP_ERROR_SERVICES,
    LogStatus,
    NeedsYouItem,
    NeedsYouSource,
    TrafficData,
    build_view,
    finite,
    has_timelines,
    log_statuses,
    new_error_sources,
    render_html,
    render_text,
    split_alerts,
    timeline_index,
)
from src.report.storage import StorageData, collect_storage
from src.report.traffic import collect_traffic
from src.report.updates import ImageUpdatesData, collect_image_updates

logger = logging.getLogger(__name__)

__all__ = ["REPORT_SENT_BY", "GeneratedReport", "ReportData", "generate_report"]

DEFAULT_TIMEOUT_SECONDS = 15

# ---------------------------------------------------------------------------
# Retry helpers for the LLM call
# ---------------------------------------------------------------------------

# Initial delay before the first retry (seconds).
_RETRY_INITIAL_DELAY = 30.0
# Multiply delay by this factor after each retry.
_RETRY_BACKOFF_FACTOR = 2.0
# Cap individual retry delays at 30 minutes.
_RETRY_MAX_DELAY = 1800.0
# What _generate_narrative returns when the LLM call failed for good.
NARRATIVE_UNAVAILABLE = "Narrative unavailable — LLM call failed"

# The previous report's text given to the LLM, cut to this many characters.
_PREVIOUS_REPORT_CHARS = 3000
# Services listed in the LLM's input, largest first.
_LLM_TOP_SERVICES = 10
# Longest "needs you" title and action kept from the LLM.
_TITLE_CHARS = 160
_ACTION_CHARS = 240
# Longest log line quoted in a rule-based item.
_SAMPLE_CHARS = 120
# The timeline query (W7): hourly error counts for the table's services plus at most this many new sources outside it,
# so a new source that has stopped is not raised. A slower answer than this leaves the table without statuses.
_TIMELINE_MAX_NEW_SOURCES = 5
_TIMELINE_TIMEOUT_SECONDS = 30


# ---------------------------------------------------------------------------
# Structured data types
# ---------------------------------------------------------------------------


class AlertSummaryData(TypedDict):
    total_rules: int
    active_alerts: int
    alerts_by_severity: dict[str, int]
    active_alert_names: list[str]


class SLOStatusData(TypedDict):
    p95_latency_seconds: float | None
    tool_success_rate: float | None
    llm_error_rate: float | None
    availability: float | None
    component_availability: NotRequired[dict[str, float]]


class CostData(TypedDict):
    """Claude spend over the window, per app: the LLM gateway's apps plus the agent's own as ``sre-agent``."""

    by_app: dict[str, float]
    estimated_cost_usd: float  # the total; the memory store's baselines read this key
    missing: NotRequired[list[str]]  # sources that did not answer, e.g. "LLM gateway"


class LokiErrorSummary(TypedDict):
    errors_by_service: dict[str, int]
    total_errors: int
    previous_total_errors: NotRequired[int | None]
    previous_errors_by_service: NotRequired[dict[str, int]]
    error_samples: NotRequired[dict[str, str]]
    # Hourly error counts, oldest first (lookback_days * 24 hours), for the top services and new sources; both keys
    # are missing when the range query failed. ``timeline_end`` is the period's end (ISO), the hours are clock hours
    # ending at it rounded up (``render.timeline_hour_end``).
    timelines: NotRequired[dict[str, list[int]]]
    timeline_end: NotRequired[str]


class BackupGroupHealth(TypedDict):
    backup_type: str
    backup_id: str
    last_backup_ts: int
    backup_count: int
    stale: bool


class DatastoreHealth(TypedDict):
    store: str
    total_bytes: int
    used_bytes: int
    usage_percent: float


class BackupHealthData(TypedDict):
    datastores: list[DatastoreHealth]
    backups: list[BackupGroupHealth]
    stale_count: int
    total_count: int


class NeedsYouData(TypedDict):
    title: str
    action: str


class ReportData(TypedDict):
    """Everything the email shows, archived as JSON. ``src/memory/store.py`` reads alerts, slo_status, loki_errors
    and cost from it for next week's baselines."""

    generated_at: str
    lookback_days: int
    alerts: AlertSummaryData | None
    slo_status: SLOStatusData | None
    cost: CostData | None
    loki_errors: LokiErrorSummary | None
    backup_health: NotRequired[BackupHealthData | None]
    storage: NotRequired[StorageData | None]
    image_updates: NotRequired[ImageUpdatesData | None]
    spindowns: NotRequired[SpindownData | None]
    power: NotRequired[PowerData | None]
    traffic: NotRequired[TrafficData | None]
    needs_you: list[NeedsYouData]
    needs_you_source: NeedsYouSource


class GeneratedReport(NamedTuple):
    """The report's subject and both bodies. ``markdown`` is the plain-text body (markdown-like headings)."""

    markdown: str
    html: str
    subject: str


# ---------------------------------------------------------------------------
# Prometheus query helper
# ---------------------------------------------------------------------------


async def _prom_query(
    client: httpx.AsyncClient,
    prometheus_url: str,
    query: str,
) -> list[dict[str, object]]:
    """Run a Prometheus instant query, return the result list."""
    resp = await client.get(
        f"{prometheus_url}/api/v1/query",
        params={"query": query},
        timeout=DEFAULT_TIMEOUT_SECONDS,
    )
    _ = resp.raise_for_status()
    body: dict[str, object] = resp.json()
    data = body.get("data")
    if isinstance(data, dict):
        result = data.get("result")
        if isinstance(result, list):
            return result
    return []


def _scalar_value(results: list[dict[str, object]]) -> float | None:
    """Extract a single scalar float from a Prometheus instant query result; NaN and infinities are None (F3)."""
    if not results:
        return None
    first = results[0]
    value = first.get("value")
    if isinstance(value, list) and len(value) >= 2:
        try:
            return finite(float(str(value[1])))
        except (ValueError, TypeError):
            return None
    return None


# ---------------------------------------------------------------------------
# Collectors
# ---------------------------------------------------------------------------


async def _collect_alert_summary(lookback_days: int) -> AlertSummaryData:
    """Collect alert rule count and currently active alerts from Grafana."""
    settings = get_settings()
    headers = {"Authorization": f"Bearer {settings.grafana_service_account_token}"}
    _ = lookback_days  # Alert summary shows current state

    async with httpx.AsyncClient() as client:
        # Get alert rules
        rules_resp = await client.get(
            f"{settings.grafana_url}/api/v1/provisioning/alert-rules",
            headers=headers,
            timeout=DEFAULT_TIMEOUT_SECONDS,
        )
        _ = rules_resp.raise_for_status()
        rules: list[object] = rules_resp.json()
        total_rules = len(rules)

        # Get active alerts
        alerts_resp = await client.get(
            f"{settings.grafana_url}/api/alertmanager/grafana/api/v2/alerts/groups",
            headers=headers,
            timeout=DEFAULT_TIMEOUT_SECONDS,
        )
        _ = alerts_resp.raise_for_status()
        groups: list[dict[str, object]] = alerts_resp.json()

        active_alerts: list[str] = []
        severity_counts: dict[str, int] = {}
        for group in groups:
            group_alerts = group.get("alerts", [])
            if not isinstance(group_alerts, list):
                continue
            for alert in group_alerts:
                if not isinstance(alert, dict):
                    continue
                status = alert.get("status", {})
                if isinstance(status, dict) and status.get("state") == "active":
                    labels = alert.get("labels", {})
                    if isinstance(labels, dict):
                        name = str(labels.get("alertname", "unknown"))
                        active_alerts.append(name)
                        severity = str(labels.get("severity", "unknown"))
                        severity_counts[severity] = severity_counts.get(severity, 0) + 1

    return AlertSummaryData(
        total_rules=total_rules,
        active_alerts=len(active_alerts),
        alerts_by_severity=severity_counts,
        active_alert_names=active_alerts,
    )


# Tool call statuses that are the client's mistake (bad arguments, a made-up tool name). They count against neither
# side of the tool success ratio; error, timeout and internal are the service's failures.
CLIENT_ERROR_STATUSES = "invalid_args|unknown_tool"
_NOT_FAILURE_STATUSES = f"success|{CLIENT_ERROR_STATUSES}"


async def _collect_slo_status(lookback_days: int) -> SLOStatusData:
    """Collect SLO metrics from Prometheus over the lookback window."""
    settings = get_settings()
    window = f"{lookback_days}d"

    async with httpx.AsyncClient() as client:
        url = settings.prometheus_url

        p95_results = await _prom_query(
            client, url, f"histogram_quantile(0.95, rate(sre_assistant_request_duration_seconds_bucket[{window}]))"
        )
        p95 = _scalar_value(p95_results)

        # Tool success rate: 1 - (service failures / calls that were not client mistakes)
        tool_total = await _prom_query(
            client, url, f'sum(increase(sre_assistant_tool_calls_total{{status!~"{CLIENT_ERROR_STATUSES}"}}[{window}]))'
        )
        tool_errors = await _prom_query(
            client, url, f'sum(increase(sre_assistant_tool_calls_total{{status!~"{_NOT_FAILURE_STATUSES}"}}[{window}]))'
        )
        total_val = _scalar_value(tool_total)
        error_val = _scalar_value(tool_errors)
        tool_success: float | None = None
        if total_val is not None and total_val > 0:
            tool_success = 1.0 - ((error_val or 0.0) / total_val)

        # LLM error rate
        llm_total = await _prom_query(client, url, f"sum(increase(sre_assistant_llm_calls_total[{window}]))")
        llm_errors = await _prom_query(
            client, url, f'sum(increase(sre_assistant_llm_calls_total{{status="error"}}[{window}]))'
        )
        llm_total_val = _scalar_value(llm_total)
        llm_error_val = _scalar_value(llm_errors)
        llm_error_rate: float | None = None
        if llm_total_val is not None and llm_total_val > 0:
            llm_error_rate = (llm_error_val or 0.0) / llm_total_val

        # Availability: per-component and overall average
        avail_results = await _prom_query(client, url, f"avg_over_time(sre_assistant_component_healthy[{window}])")
        availability: float | None = None
        component_availability: dict[str, float] = {}
        if avail_results:
            for r in avail_results:
                if isinstance(r, dict):
                    metric = r.get("metric", {})
                    val = _scalar_value([r])
                    if val is not None and isinstance(metric, dict):
                        component = str(metric.get("component", "unknown"))
                        component_availability[component] = val
            if component_availability:
                availability = sum(component_availability.values()) / len(component_availability)

    return SLOStatusData(
        p95_latency_seconds=p95,
        tool_success_rate=tool_success,
        llm_error_rate=llm_error_rate,
        availability=availability,
        component_availability=component_availability,
    )


async def _collect_claude_cost(lookback_days: int) -> CostData:
    """Claude spend per app over the window: the LLM gateway's ``app`` label plus the agent's own estimate.

    The agent does not call through the gateway, so its counter is added as ``sre-agent``. Apps under half a cent are
    left out. When one of the two queries fails the other is kept and the failed source is listed in ``missing``;
    when both fail the error propagates and the section shows "no data".
    """
    settings = get_settings()
    window = f"{lookback_days}d"
    gateway_query = f"sum by (app) (increase(llm_gateway_cost_usd_total[{window}]))"
    agent_query = f"sum(increase(sre_assistant_llm_estimated_cost_dollars_total[{window}]))"

    async with httpx.AsyncClient() as client:
        gateway, agent = await asyncio.gather(
            _prom_query(client, settings.prometheus_url, gateway_query),
            _prom_query(client, settings.prometheus_url, agent_query),
            return_exceptions=True,
        )

    if isinstance(gateway, BaseException) and isinstance(agent, BaseException):
        raise gateway

    by_app: dict[str, float] = {}
    missing: list[str] = []
    if isinstance(gateway, BaseException):
        logger.warning("Claude cost: the LLM gateway query failed: %s", gateway)
        missing.append("LLM gateway")
    else:
        for series in gateway:
            metric = series.get("metric", {})
            app = str(metric.get("app", "unknown")) if isinstance(metric, dict) else "unknown"
            value = _scalar_value([series])
            if value is not None:
                by_app[app] = by_app.get(app, 0.0) + value
    if isinstance(agent, BaseException):
        logger.warning("Claude cost: the agent's cost query failed: %s", agent)
        missing.append("sre-agent")
    else:
        own = _scalar_value(agent)
        if own is not None:
            by_app["sre-agent"] = by_app.get("sre-agent", 0.0) + own

    kept = {app: round(usd, 4) for app, usd in by_app.items() if usd >= MIN_APP_COST_USD}
    result = CostData(by_app=kept, estimated_cost_usd=round(sum(kept.values()), 4))
    if missing:
        result["missing"] = missing
    return result


def _normalize_service_name(name: str) -> str:
    """Normalize a service name so that e.g. 'node-exporter' and 'node_exporter' merge."""
    return name.replace("-", "_")


def _aggregate_by_normalized_name(raw: dict[str, int]) -> dict[str, int]:
    """Merge service counts whose names differ only by hyphens vs underscores.

    Keeps the variant with the highest count as the canonical name.
    """
    # Group by normalized key
    groups: dict[str, list[tuple[str, int]]] = {}
    for name, count in raw.items():
        key = _normalize_service_name(name)
        groups.setdefault(key, []).append((name, count))

    merged: dict[str, int] = {}
    for variants in groups.values():
        # Pick the name with the highest count as canonical
        canonical = max(variants, key=lambda x: x[1])[0]
        merged[canonical] = sum(c for _, c in variants)
    return merged


def _parse_loki_service_counts(body: dict[str, object]) -> dict[str, int]:
    """Extract per-service error counts from a Loki instant-query response."""
    raw: dict[str, int] = {}
    data = body.get("data")
    if isinstance(data, dict):
        result = data.get("result")
        if isinstance(result, list):
            for r in result:
                if isinstance(r, dict):
                    metric = r.get("metric", {})
                    if isinstance(metric, dict):
                        service = str(metric.get("service_name", "unknown"))
                        val = _scalar_value([r])
                        if val is not None:
                            raw[service] = int(val)
    return _aggregate_by_normalized_name(raw)


async def _collect_loki_errors(lookback_days: int) -> LokiErrorSummary | None:
    """Collect error log counts by service from Loki with previous-period comparison.

    Also fetches one representative error line per top-5 service.
    Returns None if Loki is not configured.
    """
    settings = get_settings()
    if not settings.loki_url:
        return None

    end = datetime.now(UTC)
    end_ns = int(end.timestamp() * 1e9)
    current_logql = f'sum by (service_name) (count_over_time({{detected_level=~"error|critical"}}[{lookback_days}d]))'
    previous_logql = (
        f'sum by (service_name) (count_over_time({{detected_level=~"error|critical"}}[{lookback_days}d]'
        f" offset {lookback_days}d))"
    )

    async with httpx.AsyncClient() as client:
        current_resp, previous_resp = await asyncio.gather(
            client.get(
                f"{settings.loki_url}/loki/api/v1/query",
                params={"query": current_logql, "time": str(end_ns)},
                timeout=DEFAULT_TIMEOUT_SECONDS,
            ),
            client.get(
                f"{settings.loki_url}/loki/api/v1/query",
                params={"query": previous_logql, "time": str(end_ns)},
                timeout=DEFAULT_TIMEOUT_SECONDS,
            ),
        )
        _ = current_resp.raise_for_status()
        current_body: dict[str, object] = current_resp.json()

        previous_by_service: dict[str, int] | None = None
        previous_total: int | None = None
        try:
            _ = previous_resp.raise_for_status()
            prev_body: dict[str, object] = previous_resp.json()
            previous_by_service = _parse_loki_service_counts(prev_body)
            previous_total = sum(previous_by_service.values())
        except Exception:
            logger.debug("Previous-period Loki query failed; omitting comparison")

    errors_by_service = _parse_loki_service_counts(current_body)
    total = sum(errors_by_service.values())

    result = LokiErrorSummary(errors_by_service=errors_by_service, total_errors=total)
    if previous_total is not None:
        result["previous_total_errors"] = previous_total
    if previous_by_service is not None:
        result["previous_errors_by_service"] = previous_by_service

    # One representative error line per top-5 service, and the hourly timeline of the services the email rates.
    error_samples, timelines = await asyncio.gather(
        _collect_loki_error_samples(settings.loki_url, errors_by_service, lookback_days),
        _collect_loki_timelines(settings.loki_url, _timeline_services(result), lookback_days, end),
    )
    result["error_samples"] = error_samples
    if timelines is not None:
        result["timelines"] = timelines
        result["timeline_end"] = end.isoformat()
    return result


def _timeline_services(loki: LokiErrorSummary) -> list[str]:
    """The services whose timeline the email needs: the table's top five, then new sources outside it."""
    ranked = sorted(loki["errors_by_service"], key=lambda s: loki["errors_by_service"][s], reverse=True)
    top = ranked[:TOP_ERROR_SERVICES]
    new = [service for service, _ in new_error_sources(loki) if service not in top]
    return top + new[:_TIMELINE_MAX_NEW_SOURCES]


def _service_regex(services: Sequence[str]) -> str:
    """A LogQL regex matching *services*, escaped for a double-quoted LogQL string.

    ``-`` and ``_`` match either, as the counts merge names that differ only in them
    (``_aggregate_by_normalized_name``); everything else is matched literally.
    """
    alternatives = ["[-_]".join(re.escape(piece) for piece in re.split(r"[-_]", service)) for service in services]
    return "|".join(alternatives).replace("\\", "\\\\").replace('"', '\\"')


def _timeline_logql(services: Sequence[str]) -> str:
    selector = f'{{detected_level=~"error|critical", service_name=~"{_service_regex(services)}"}}'
    return f"sum by (service_name) (count_over_time({selector}[1h]))"


def _parse_loki_timelines(
    body: Mapping[str, Any], services: Sequence[str], end: datetime, hours: int
) -> dict[str, list[int]]:
    """Hourly counts per service from a Loki matrix response, ``hours`` long, oldest first.

    Each point counts in the hour that ends at its stamp (``render.timeline_index``); points outside the period are
    dropped. Series whose names differ only in ``-``/``_`` add up under the counts' name; a service Loki returned
    nothing for gets an all-zero timeline.
    """
    canonical = {_normalize_service_name(service): service for service in services}
    timelines = {service: [0] * hours for service in services}
    for series in body["data"]["result"]:
        name = canonical.get(_normalize_service_name(str(series["metric"].get("service_name", ""))))
        if name is None:
            continue
        for stamp, value in series["values"]:
            index = timeline_index(float(stamp), end, hours)
            if index is not None:
                timelines[name][index] += int(float(value))
    return timelines


async def _collect_loki_timelines(
    loki_url: str, services: Sequence[str], lookback_days: int, end: datetime
) -> dict[str, list[int]] | None:
    """One hourly range query over the period for *services* only. None when there are none or the query fails:
    the table then shows counts without status (logged, never raised)."""
    if not services:
        return None
    # Ask on whole hours, ending at *end* rounded up: every point then sits on a clock hour and covers exactly one hour
    # of the timeline (the running hour included), whether or not this Loki aligns its steps.
    end_s = math.ceil(end.timestamp() / 3600) * 3600
    end_ns = end_s * 10**9
    start_ns = end_ns - lookback_days * 86400 * 10**9
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{loki_url}/loki/api/v1/query_range",
                params={"query": _timeline_logql(services), "start": str(start_ns), "end": str(end_ns), "step": "1h"},
                timeout=_TIMELINE_TIMEOUT_SECONDS,
            )
            _ = resp.raise_for_status()
            return _parse_loki_timelines(resp.json(), services, end, lookback_days * 24)
    except Exception as exc:
        logger.warning("Loki timeline query failed (%s); the log-errors table shows no status", exc)
        return None


async def _collect_loki_error_samples(
    loki_url: str,
    errors_by_service: dict[str, int],
    lookback_days: int,
) -> dict[str, str]:
    """Fetch one recent error log line per top-N service from Loki."""
    max_sample_services = 5
    top_services = sorted(errors_by_service, key=errors_by_service.get, reverse=True)[:max_sample_services]  # type: ignore[arg-type]
    if not top_services:
        return {}

    end = datetime.now(UTC)
    start_ns = str(int((end.timestamp() - lookback_days * 86400) * 1e9))
    end_ns = str(int(end.timestamp() * 1e9))

    samples: dict[str, str] = {}

    async def _fetch_sample(service: str) -> tuple[str, str]:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{loki_url}/loki/api/v1/query_range",
                params={
                    "query": f'{{service_name="{service}", detected_level=~"error|critical"}}',
                    "start": start_ns,
                    "end": end_ns,
                    "limit": "1",
                    "direction": "backward",
                },
                timeout=DEFAULT_TIMEOUT_SECONDS,
            )
            _ = resp.raise_for_status()
            body: dict[str, object] = resp.json()
            data = body.get("data")
            if isinstance(data, dict):
                result_list = data.get("result")
                if isinstance(result_list, list):
                    for stream in result_list:
                        if isinstance(stream, dict):
                            values = stream.get("values")
                            if isinstance(values, list) and values:
                                first_entry = values[0]
                                if isinstance(first_entry, list) and len(first_entry) >= 2:
                                    line = str(first_entry[1])[:200]
                                    return service, line
        return service, ""

    results = await asyncio.gather(*[_fetch_sample(s) for s in top_services], return_exceptions=True)
    for r in results:
        if isinstance(r, tuple):
            svc, line = r
            if line:
                samples[svc] = line
        elif isinstance(r, BaseException):
            logger.debug("Error sample fetch failed: %s", r)
    return samples


async def _collect_backup_health(lookback_days: int) -> BackupHealthData | None:
    """Collect backup health from PBS. Returns None if PBS not configured."""
    settings = get_settings()
    if not settings.pbs_url:
        return None

    _ = lookback_days  # backup health shows current state
    headers = {
        "Authorization": f"PBSAPIToken={settings.pbs_api_token}",
        "Accept": "application/json",
    }
    verify: ssl.SSLContext | bool = False
    if settings.pbs_verify_ssl:
        verify = ssl.create_default_context(cafile=settings.pbs_ca_cert) if settings.pbs_ca_cert else True

    base = f"{settings.pbs_url}/api2/json"
    stale_threshold = 86400  # 24 hours in seconds

    async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT_SECONDS, verify=verify) as client:
        ds_resp = await client.get(f"{base}/status/datastore-usage", headers=headers)
        _ = ds_resp.raise_for_status()
        ds_raw: dict[str, object] = ds_resp.json()  # pyright: ignore[reportAny]
        ds_list: list[object] = ds_raw.get("data", [])  # type: ignore[assignment]

        datastores: list[DatastoreHealth] = []
        for ds in ds_list:
            if isinstance(ds, dict):
                total = int(ds.get("total", 0))
                used = int(ds.get("used", 0))
                pct = (used / total * 100) if total > 0 else 0.0
                datastores.append(
                    DatastoreHealth(
                        store=str(ds.get("store", "unknown")),
                        total_bytes=total,
                        used_bytes=used,
                        usage_percent=round(pct, 1),
                    )
                )

        # Fetch backup groups from each datastore
        all_backups: list[BackupGroupHealth] = []
        for ds in datastores:
            try:
                groups_resp = await client.get(f"{base}/admin/datastore/{ds['store']}/groups", headers=headers)
                _ = groups_resp.raise_for_status()
                groups_raw: dict[str, object] = groups_resp.json()  # pyright: ignore[reportAny]
                groups_list: list[object] = groups_raw.get("data", [])  # type: ignore[assignment]

                now_ts = int(datetime.now(UTC).timestamp())
                for g in groups_list:
                    if isinstance(g, dict):
                        # PBS API uses hyphenated keys
                        last_ts = int(
                            g.get("last-backup", g.get("last_backup", 0))  # type: ignore[arg-type]
                        )
                        all_backups.append(
                            BackupGroupHealth(
                                backup_type=str(g.get("backup-type", g.get("backup_type", "?"))),
                                backup_id=str(g.get("backup-id", g.get("backup_id", "?"))),
                                last_backup_ts=last_ts,
                                backup_count=int(
                                    g.get("backup-count", g.get("backup_count", 0))  # type: ignore[arg-type]
                                ),
                                stale=(now_ts - last_ts) > stale_threshold if last_ts > 0 else True,
                            )
                        )
            except Exception:
                logger.debug("Failed to fetch backup groups for datastore %s", ds["store"])

    stale_count = sum(1 for b in all_backups if b["stale"])
    return BackupHealthData(
        datastores=datastores,
        backups=all_backups,
        stale_count=stale_count,
        total_count=len(all_backups),
    )


# ---------------------------------------------------------------------------
# Collect all data
# ---------------------------------------------------------------------------


async def _collect_site_traffic(lookback_days: int) -> TrafficData | None:
    """The Traefik rows (Loki) and the Cloudflare rows, side by side: different backends, so asked at the same time.

    A Cloudflare failure never costs the Traefik rows: it becomes a "could not be read" line.
    """
    traefik, cloudflare = await asyncio.gather(
        collect_traffic(lookback_days), collect_cloudflare(lookback_days), return_exceptions=True
    )
    if isinstance(traefik, BaseException):
        logger.warning("Site traffic: the Traefik collector failed: %s", type(traefik).__name__)
        traefik = None
    if isinstance(cloudflare, BaseException):
        logger.warning("Site traffic: the Cloudflare collector failed: %s", type(cloudflare).__name__)
        cloudflare = CloudflareTraffic(state="failed")
    return merge_traffic(traefik, cloudflare)


async def collect_report_data(lookback_days: int) -> dict[str, object]:
    """Run all collectors concurrently, returning partial data on failures."""
    collectors = {
        "alerts": _collect_alert_summary(lookback_days),
        "slo_status": _collect_slo_status(lookback_days),
        "cost": _collect_claude_cost(lookback_days),
        "loki_errors": _collect_loki_errors(lookback_days),
        "backup_health": _collect_backup_health(lookback_days),
        "storage": collect_storage(),
        "image_updates": collect_image_updates(),
        "spindowns": collect_spindowns(lookback_days),
        "power": collect_power(lookback_days),
        "traffic": _collect_site_traffic(lookback_days),
    }

    results: dict[str, object] = {}
    gathered = await asyncio.gather(*collectors.values(), return_exceptions=True)

    for key, result in zip(collectors.keys(), gathered, strict=True):
        if isinstance(result, BaseException):
            logger.warning("Collector %s failed: %s", key, result)
            results[key] = None
        else:
            results[key] = result

    return results


# ---------------------------------------------------------------------------
# "Needs you": the LLM's input, its call, its answer and the rule-based fallback
# ---------------------------------------------------------------------------


def _needs_you_input(data: Mapping[str, Any]) -> dict[str, object]:
    """The compact, relevant slice of the collected data the LLM reads: no image-update alerts, no NaN."""
    alerts = cast("AlertSummaryData | None", data.get("alerts"))
    image_updates, others = split_alerts(alerts)

    slo = cast("SLOStatusData | None", data.get("slo_status"))
    agent_slo: dict[str, float | None] | None = None
    degraded: dict[str, float] = {}
    if slo is not None:
        agent_slo = {
            "availability": finite(slo.get("availability")),
            "tool_success_rate": finite(slo.get("tool_success_rate")),
            "llm_error_rate": finite(slo.get("llm_error_rate")),
        }
        for component, value in slo.get("component_availability", {}).items():
            clean = finite(value)
            if clean is not None and clean < DEGRADED_AVAILABILITY:
                degraded[component] = round(clean, 5)

    loki = cast("LokiErrorSummary | None", data.get("loki_errors"))
    log_errors: dict[str, object] | None = None
    if loki is not None:
        previous = loki.get("previous_errors_by_service")
        samples = loki.get("error_samples", {})
        statuses = log_statuses(loki)
        top: list[dict[str, object]] = []
        for service, count in sorted(loki["errors_by_service"].items(), key=lambda i: i[1], reverse=True)[
            :_LLM_TOP_SERVICES
        ]:
            entry: dict[str, object] = {
                "service": service,
                "errors": count,
                "last_week": previous.get(service, 0) if previous is not None else None,
            }
            if service in statuses:
                entry["status"] = _llm_status(statuses[service])
            if service in samples:
                entry["latest_error"] = samples[service]
            top.append(entry)
        log_errors = {
            "total": loki["total_errors"],
            "last_week_total": loki.get("previous_total_errors"),
            # A new source that has stopped is not offered; one without a timeline is (no status to say otherwise).
            "new_sources": [
                service
                for service, _ in new_error_sources(loki)
                if service not in statuses or statuses[service].state == "red"
            ],
            "top_services": top,
        }

    backup = cast("BackupHealthData | None", data.get("backup_health"))
    backups: dict[str, object] | None = None
    if backup is not None:
        backups = {
            "groups": len(backup["backups"]),
            "stale": [f"{g['backup_type']}/{g['backup_id']}" for g in backup["backups"] if g["stale"]],
            "datastores_percent_used": {d["store"]: finite(d["usage_percent"]) for d in backup["datastores"]},
        }

    storage = cast("StorageData | None", data.get("storage"))
    updates = cast("ImageUpdatesData | None", data.get("image_updates"))
    cost = cast("CostData | None", data.get("cost"))
    return {
        "period_days": data.get("lookback_days", 7),
        "firing_alerts": dict(Counter(others)),
        "image_update_alerts_left_out": image_updates,
        "disks_percent_used": None
        if storage is None
        else {f"{d['where']} {d['name']}": finite(d["usage_percent"]) for d in storage["disks"]},
        "image_updates_waiting_for_john": None
        if updates is None
        else [u["container"] for u in updates["updates"] if u["advisor"] == "needs_you"],
        "agent_slo": agent_slo,
        "components_below_99_95_percent": degraded,
        "log_errors": log_errors,
        "backups": backups,
        "claude_cost_usd": None if cost is None else {"total": cost["estimated_cost_usd"], "by_app": cost["by_app"]},
    }


def _llm_status(status: LogStatus) -> str:
    """A service's status for the LLM: ``red: still happening (new)``, ``grey: ...``, ``green: stopped``."""
    if status.state == "stopped":
        return "green: stopped"
    reason = f" ({status.reason})" if status.reason else ""
    return f"{status.state}: still happening{reason}"


_NEEDS_YOU_PROMPT = """\
You write the "Needs you" list at the top of John's weekly homelab report. From the data below, pick at most \
3 things John must act on, most important first. Leave out container image updates (another email covers them) \
and anything normal or improving. A log-error service with a status counts only when its status starts with "red" \
(still happening: new, rising or constant); never raise one that has stopped or is at its usual level. A failing \
login or token, a stale backup, a firing alert and a red log-error service are typical items.

Reply with only a JSON array, no other text:
[{"title": "<what is wrong, one short sentence naming the service>", \
"action": "<what John should do, one short sentence>"}]
Reply [] when nothing needs John.

Do not write counts, percentages, costs or dates: the report shows the numbers beside your list.

Data:
```json
{data}
```"""


async def _generate_narrative(
    collected_data: Mapping[str, Any],
    previous_report: str | None = None,
    max_retry_seconds: float = 0,
) -> str:
    """Ask the LLM for the "Needs you" items (a JSON array) and return its raw answer.

    One call, with the compact data from ``_needs_you_input`` and the previous report's text for context. On failure
    returns a string starting with ``NARRATIVE_UNAVAILABLE``; ``_generate_needs_you`` then uses the rules.

    Args:
        collected_data: Structured report data from collectors.
        previous_report: Previous report text for trend comparison.
        max_retry_seconds: Maximum wall-clock time (seconds) to spend
            retrying on transient errors (429, 5xx, network).  ``0`` means
            no retries — fail immediately (backwards-compatible default).
            The scheduled weekly report passes a large budget (e.g. 21 600 s
            = 6 hours) so the report is delayed rather than sent without Claude's list.
    """
    settings = get_settings()

    payload = json.dumps(_needs_you_input(collected_data), indent=2, default=str)
    user_prompt = _NEEDS_YOU_PROMPT.replace("{data}", payload)
    if previous_report:
        truncated = previous_report[:_PREVIOUS_REPORT_CHARS]
        user_prompt += (
            "\n\nLast week's report, for context (say a problem is still there when it continues):\n"
            f"```\n{truncated}\n```"
        )

    system_text = "You are an SRE assistant writing the action list of a weekly reliability report."
    if settings.llm_provider == "anthropic" and _is_oauth_token(settings.anthropic_api_key):
        system_text = "You are Claude Code, Anthropic's official CLI for Claude.\n\n" + system_text

    messages = [SystemMessage(content=system_text), HumanMessage(content=user_prompt)]

    deadline = time.monotonic() + max_retry_seconds
    delay = _RETRY_INITIAL_DELAY
    attempt = 0

    while True:
        attempt += 1
        try:
            llm = create_llm(settings, temperature=0.3)
            response = await llm.ainvoke(messages)
            return str(response.content)
        except Exception as exc:
            remaining = deadline - time.monotonic()
            if _is_retryable_llm_error(exc) and remaining > 0:
                sleep_for = min(delay, remaining, _RETRY_MAX_DELAY)
                logger.warning(
                    "Narrative LLM call failed (attempt %d, %s), retrying in %.0fs (%.0fs remaining in budget)",
                    attempt,
                    type(exc).__name__,
                    sleep_for,
                    remaining,
                )
                await asyncio.sleep(sleep_for)
                delay = min(delay * _RETRY_BACKOFF_FACTOR, _RETRY_MAX_DELAY)
                continue

            logger.exception("Failed to generate narrative (attempt %d)", attempt)
            return f"{NARRATIVE_UNAVAILABLE}: {exc}"


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def parse_needs_you(text: str) -> list[NeedsYouItem] | None:
    """The LLM's JSON array as at most ``MAX_NEEDS_YOU`` items, or None when it is not a usable answer.

    Tolerates a code fence and prose around the array. Items without a string title are skipped; an answer whose
    items are all unusable is None, so the rules take over. ``[]`` is a valid answer: nothing needs John.
    """
    if text.startswith(NARRATIVE_UNAVAILABLE):
        return None
    start, end = text.find("["), text.rfind("]")
    if start == -1 or end < start:
        return None
    try:
        raw = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(raw, list):
        return None
    items: list[NeedsYouItem] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        title, action = entry.get("title"), entry.get("action")
        if not isinstance(title, str) or not title.strip():
            continue
        items.append(
            NeedsYouItem(
                title=_clip(title, _TITLE_CHARS),
                action=_clip(action, _ACTION_CHARS) if isinstance(action, str) else "",
            )
        )
    if raw and not items:
        return None
    return items[:MAX_NEEDS_YOU]


def rule_based_needs_you(data: Mapping[str, Any]) -> list[NeedsYouItem]:
    """The "Needs you" list from fixed rules, for when the LLM fails: at most ``MAX_NEEDS_YOU`` items, in order of
    stale backups, a full datastore, a full disk, an image update waiting for approval, firing alerts other than
    image updates, log-error services still happening and red (without timelines: new error sources) and components
    below the 99.5% availability SLO."""
    items: list[NeedsYouItem] = []

    backup = cast("BackupHealthData | None", data.get("backup_health"))
    if backup is not None:
        stale = [f"{g['backup_type']}/{g['backup_id']}" for g in backup["backups"] if g["stale"]]
        if stale:
            noun = "1 backup is" if len(stale) == 1 else f"{len(stale)} backups are"
            items.append(
                NeedsYouItem(
                    title=f"{noun} stale: {', '.join(stale)}.",
                    action="Check the PBS backup job and the guests it missed.",
                )
            )
        for store in backup["datastores"]:
            percent = finite(store["usage_percent"])
            if percent is not None and percent > DATASTORE_FULL_PERCENT:
                items.append(
                    NeedsYouItem(
                        title=f"PBS datastore {store['store']} is {percent:.0f}% full.",
                        action="Prune old snapshots or add space.",
                    )
                )

    storage = cast("StorageData | None", data.get("storage"))
    for disk in storage["disks"] if storage is not None else []:
        percent = finite(disk["usage_percent"])
        if percent is not None and percent > DISK_FULL_PERCENT:
            items.append(
                NeedsYouItem(
                    title=f"{disk['where']} disk {disk['name']} is {percent:.0f}% full.",
                    action="Find what grew and delete or move it, or add space.",
                )
            )

    updates = cast("ImageUpdatesData | None", data.get("image_updates"))
    waiting = [u["container"] for u in updates["updates"] if u["advisor"] == "needs_you"] if updates else []
    if waiting:
        items.append(
            NeedsYouItem(
                title=f"The Upgrade Advisor waits for your approval: {', '.join(waiting)}.",
                action="Read its verdict in the advisor email and approve or skip it.",
            )
        )

    _, others = split_alerts(cast("AlertSummaryData | None", data.get("alerts")))
    if others:
        counts = Counter(others)
        names = ", ".join(name if n == 1 else f"{name} ({n})" for name, n in counts.items())
        label = "Grafana alert firing" if len(counts) == 1 else "Grafana alerts firing"
        items.append(NeedsYouItem(title=f"{label}: {names}.", action="Open Grafana's alert list and check it."))

    loki = cast("LokiErrorSummary | None", data.get("loki_errors"))
    samples = loki.get("error_samples", {}) if loki is not None else {}
    for service, title in _log_error_candidates(loki):
        sample = samples.get(service)
        action = "Check its logs in Loki."
        if sample:
            action = f"Latest: {_clip(sample, _SAMPLE_CHARS)} {action}"
        items.append(NeedsYouItem(title=title, action=action))

    slo = cast("SLOStatusData | None", data.get("slo_status"))
    if slo is not None:
        components = {name: finite(value) for name, value in slo.get("component_availability", {}).items()}
        low = sorted(
            (
                (name, value)
                for name, value in components.items()
                if value is not None and value < NEEDS_YOU_AVAILABILITY
            ),
            key=lambda item: item[1],
        )
        items += [
            NeedsYouItem(
                title=f"SRE agent component {name} was up {value * 100:.2f}% of the week.",
                action="Check the agent's /health and its logs.",
            )
            for name, value in low
        ]

    return items[:MAX_NEEDS_YOU]


def _log_error_candidates(loki: LokiErrorSummary | None) -> list[tuple[str, str]]:
    """(service, item title) for the log-error services that may need John, largest first: those still happening and
    red; without timelines (the range query failed), W2's new error sources."""
    if loki is None:
        return []
    if not has_timelines(loki):
        return [(service, f"{service}: {count:,} errors, new this week.") for service, count in new_error_sources(loki)]
    counts = loki["errors_by_service"]
    red = [(service, status) for service, status in log_statuses(loki).items() if status.state == "red"]
    red.sort(key=lambda item: counts.get(item[0], 0), reverse=True)
    return [
        (service, f"{service}: {counts.get(service, 0):,} errors, still happening ({status.reason}).")
        for service, status in red
    ]


async def _generate_needs_you(
    data: ReportData,
    previous_report: str | None,
    max_retry_seconds: float,
) -> tuple[list[NeedsYouItem], NeedsYouSource]:
    """Claude's "Needs you" items, or the rules' when its call fails or its answer is unusable."""
    answer = await _generate_narrative(data, previous_report=previous_report, max_retry_seconds=max_retry_seconds)
    items = parse_needs_you(answer)
    if items is None:
        logger.warning("The LLM gave no usable 'needs you' list; using the rule-based one")
        return rule_based_needs_you(data), "rules"
    return items, "claude"


# ---------------------------------------------------------------------------
# Inline styles the Upgrade Advisor's emails share (src/upgrades/email.py). The weekly report's own styles are in
# src/report/render.py.
# ---------------------------------------------------------------------------

_BODY_STYLE = (
    "font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; "
    "color: #1a1a2e; background-color: #f8f9fa; margin: 0; padding: 0;"
)
_CONTAINER_STYLE = "max-width: 680px; margin: 0 auto; padding: 24px 20px;"
_HEADER_STYLE = (
    "font-size: 22px; font-weight: 700; color: #1a1a2e; "
    "border-bottom: 3px solid #4361ee; padding-bottom: 12px; margin-bottom: 4px;"
)
_SECTION_STYLE = (
    "background: #ffffff; border: 1px solid #dee2e6; border-radius: 8px; padding: 20px; margin-bottom: 16px;"
)
_H2_STYLE = "font-size: 16px; font-weight: 600; color: #1a1a2e; margin: 0 0 12px 0;"
_BULLET_STYLE = "margin: 4px 0; padding: 0; line-height: 1.6;"
_FOOTER_STYLE = "font-size: 11px; color: #adb5bd; text-align: center; margin-top: 24px;"


# ---------------------------------------------------------------------------
# Top-level entry point
# ---------------------------------------------------------------------------


async def generate_report(
    lookback_days: int | None = None,
    max_narrative_retry_seconds: float = 0,
) -> GeneratedReport:
    """Generate the weekly reliability report: subject, plain text and HTML.

    Collects the data, asks the LLM for the "Needs you" list (rules if it fails), renders layout A from one view
    model, then archives the plain text and the data to the memory store (if configured) and computes baselines.
    The previous archived report gives the LLM last week's context.

    Args:
        lookback_days: Number of days to look back. Defaults to settings value.
        max_narrative_retry_seconds: Wall-clock budget for retrying the LLM
            call on transient errors.  ``0`` = no retries.
    """
    settings = get_settings()
    days = lookback_days if lookback_days is not None else settings.report_lookback_days

    collected = await collect_report_data(days)

    report_data = ReportData(
        generated_at=datetime.now(UTC).isoformat(),
        lookback_days=days,
        alerts=cast("AlertSummaryData | None", collected.get("alerts")),
        slo_status=cast("SLOStatusData | None", collected.get("slo_status")),
        cost=cast("CostData | None", collected.get("cost")),
        loki_errors=cast("LokiErrorSummary | None", collected.get("loki_errors")),
        backup_health=cast("BackupHealthData | None", collected.get("backup_health")),
        storage=cast("StorageData | None", collected.get("storage")),
        image_updates=cast("ImageUpdatesData | None", collected.get("image_updates")),
        spindowns=cast("SpindownData | None", collected.get("spindowns")),
        power=cast("PowerData | None", collected.get("power")),
        traffic=cast("TrafficData | None", collected.get("traffic")),
        needs_you=[],
        needs_you_source="claude",
    )

    previous_report = _load_previous_report()
    items, source = await _generate_needs_you(report_data, previous_report, max_narrative_retry_seconds)
    report_data["needs_you"] = [NeedsYouData(title=i.title, action=i.action) for i in items]
    report_data["needs_you_source"] = source

    view = build_view(
        report_data,
        timezone=settings.user_timezone,
        cost_warn_usd=settings.report_cost_warn_usd,
        traffic=report_data.get("traffic"),
    )
    text = render_text(view)
    html = render_html(view)

    # Archive report and compute baselines (non-blocking, best-effort)
    _archive_report(report_data, text)
    await _compute_post_report_baselines(days)

    return GeneratedReport(markdown=text, html=html, subject=view.subject)


def _load_previous_report() -> str | None:
    """Load the most recent archived report for narrative context.

    Returns None if memory is not configured or no previous report exists.
    """
    try:
        from src.memory.store import get_initialized_connection, get_latest_report, is_memory_configured

        if not is_memory_configured():
            return None
        conn = get_initialized_connection()
        try:
            report = get_latest_report(conn)
            if report is None:
                return None
            return report["report_markdown"]
        finally:
            conn.close()
    except Exception:
        logger.warning("Could not load previous report from memory store", exc_info=True)
        return None


def _archivable(value: object) -> object:
    """JSON for what ``json`` cannot write itself: dataclasses (the traffic) as dicts, anything else as text."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    return str(value)


def _archive_report(report_data: ReportData, text: str) -> None:
    """Save the report's plain-text body and its data to the memory store (best-effort, never raises)."""
    try:
        from src.memory.store import (
            _extract_report_metrics,
            get_initialized_connection,
            is_memory_configured,
            save_report,
        )

        if not is_memory_configured():
            return
        data_json = json.dumps(dict(report_data), default=_archivable)
        metrics = _extract_report_metrics(data_json)
        conn = get_initialized_connection()
        try:
            save_report(
                conn,
                generated_at=report_data["generated_at"],
                lookback_days=report_data["lookback_days"],
                report_markdown=text,
                report_data=data_json,
                active_alerts=int(metrics.get("active_alerts", 0)),
                slo_failures=int(metrics.get("slo_failures", 0)),
                total_log_errors=int(metrics.get("total_log_errors", 0)),
                estimated_cost=float(metrics.get("estimated_cost", 0.0)),
            )
            logger.info("Report archived to memory store")
        finally:
            conn.close()
    except Exception:
        logger.warning("Failed to archive report to memory store", exc_info=True)


async def _compute_post_report_baselines(lookback_days: int) -> None:
    """Compute and store metric baselines after report generation (best-effort)."""
    try:
        from src.memory.baselines import compute_and_store_baselines

        count = await compute_and_store_baselines(lookback_days)
        if count > 0:
            logger.info("Stored %d metric baselines", count)
    except Exception:
        logger.debug("Failed to compute/store baselines")
