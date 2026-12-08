"""Integration tests for the report module — mocked HTTP via respx."""

import json
import math
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import respx

from src.report.email import send_report_email
from src.report.generator import (
    GeneratedReport,
    _collect_alert_summary,
    _collect_backup_health,
    _collect_claude_cost,
    _collect_loki_errors,
    _collect_slo_status,
    _service_regex,
    collect_report_data,
    generate_report,
)
from src.report.scheduler import start_scheduler, stop_scheduler

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# Prometheus mock helper
# ---------------------------------------------------------------------------


def _prom_response(result: list[dict[str, object]]) -> dict[str, object]:
    """Build a Prometheus API /api/v1/query response envelope."""
    return {"status": "success", "data": {"resultType": "vector", "result": result}}


def _prom_scalar(value: float) -> list[dict[str, object]]:
    """Single-series Prometheus result with a scalar value."""
    return [{"metric": {}, "value": [1708300000, str(value)]}]


def _prom_by_label(label: str, entries: dict[str, float]) -> list[dict[str, object]]:
    """Multi-series Prometheus result keyed by a label."""
    return [{"metric": {label: name}, "value": [1708300000, str(val)]} for name, val in entries.items()]


# ---------------------------------------------------------------------------
# Collector tests
# ---------------------------------------------------------------------------


class TestCollectAlertSummary:
    @respx.mock
    async def test_success(self, mock_settings: Any) -> None:
        # Mock alert rules endpoint
        respx.get("http://grafana.test:3000/api/v1/provisioning/alert-rules").mock(
            return_value=httpx.Response(200, json=[{"uid": "1"}, {"uid": "2"}, {"uid": "3"}])
        )
        # Mock alert groups endpoint with one active alert
        respx.get("http://grafana.test:3000/api/alertmanager/grafana/api/v2/alerts/groups").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "labels": {},
                        "alerts": [
                            {
                                "labels": {"alertname": "HighCPU", "severity": "critical"},
                                "status": {"state": "active"},
                            }
                        ],
                    }
                ],
            )
        )

        result = await _collect_alert_summary(7)

        assert result["total_rules"] == 3
        assert result["active_alerts"] == 1
        assert result["active_alert_names"] == ["HighCPU"]
        assert result["alerts_by_severity"] == {"critical": 1}

    @respx.mock
    async def test_grafana_down_raises(self, mock_settings: Any) -> None:
        respx.get("http://grafana.test:3000/api/v1/provisioning/alert-rules").mock(return_value=httpx.Response(503))

        with pytest.raises(httpx.HTTPStatusError):
            await _collect_alert_summary(7)


class TestCollectSloStatus:
    @respx.mock
    async def test_success(self, mock_settings: Any) -> None:
        # p95 latency
        respx.get("http://prometheus.test:9090/api/v1/query").mock(
            side_effect=[
                httpx.Response(200, json=_prom_response(_prom_scalar(3.5))),  # p95
                httpx.Response(200, json=_prom_response(_prom_scalar(200.0))),  # tool total
                httpx.Response(200, json=_prom_response(_prom_scalar(2.0))),  # tool errors
                httpx.Response(200, json=_prom_response(_prom_scalar(100.0))),  # llm total
                httpx.Response(200, json=_prom_response(_prom_scalar(1.0))),  # llm errors
                httpx.Response(200, json=_prom_response(_prom_scalar(0.995))),  # availability
            ]
        )

        result = await _collect_slo_status(7)

        assert result["p95_latency_seconds"] == 3.5
        assert result["tool_success_rate"] == pytest.approx(0.99)
        assert result["llm_error_rate"] == pytest.approx(0.01)
        assert result["availability"] == pytest.approx(0.995)

    @respx.mock
    async def test_nan_p95_is_none(self, mock_settings: Any) -> None:
        """No /ask requests in the window: histogram_quantile answers NaN, which must not reach the email (F3)."""
        respx.get("http://prometheus.test:9090/api/v1/query").mock(
            return_value=httpx.Response(200, json=_prom_response([{"metric": {}, "value": [1708300000, "NaN"]}]))
        )

        result = await _collect_slo_status(7)

        assert result["p95_latency_seconds"] is None
        assert result["availability"] is None
        assert result.get("component_availability") == {}

    @respx.mock
    async def test_prometheus_down_raises(self, mock_settings: Any) -> None:
        respx.get("http://prometheus.test:9090/api/v1/query").mock(return_value=httpx.Response(503))

        with pytest.raises(httpx.HTTPStatusError):
            await _collect_slo_status(7)


GATEWAY_QUERY = "sum by (app) (increase(llm_gateway_cost_usd_total[7d]))"
AGENT_QUERY = "sum(increase(sre_assistant_llm_estimated_cost_dollars_total[7d]))"


def _cost_prometheus(gateway: httpx.Response, agent: httpx.Response) -> Any:
    """Answer the two cost queries by their PromQL; anything else is a test failure."""

    def answer(request: httpx.Request) -> httpx.Response:
        query = request.url.params["query"]
        if query == GATEWAY_QUERY:
            return gateway
        if query == AGENT_QUERY:
            return agent
        raise AssertionError(f"unexpected query {query}")

    return answer


class TestCollectClaudeCost:
    @respx.mock
    async def test_per_app_plus_the_agent(self, mock_settings: Any) -> None:
        respx.get("http://prometheus.test:9090/api/v1/query").mock(
            side_effect=_cost_prometheus(
                httpx.Response(
                    200,
                    json=_prom_response(_prom_by_label("app", {"journal": 35.5401, "library": 0.06, "timer": 0.004})),
                ),
                httpx.Response(200, json=_prom_response(_prom_scalar(1.74))),
            )
        )

        result = await _collect_claude_cost(7)

        assert result["by_app"] == {"journal": pytest.approx(35.5401), "library": 0.06, "sre-agent": 1.74}
        assert result["estimated_cost_usd"] == pytest.approx(37.3401)
        assert "missing" not in result

    @respx.mock
    async def test_window_follows_the_lookback(self, mock_settings: Any) -> None:
        route = respx.get("http://prometheus.test:9090/api/v1/query").mock(
            return_value=httpx.Response(200, json=_prom_response([]))
        )

        result = await _collect_claude_cost(14)

        queries = sorted(call.request.url.params["query"] for call in route.calls)
        assert queries == [GATEWAY_QUERY.replace("7d", "14d"), AGENT_QUERY.replace("7d", "14d")]
        assert result["by_app"] == {}
        assert result["estimated_cost_usd"] == 0.0

    @respx.mock
    async def test_gateway_failure_keeps_the_agent(self, mock_settings: Any) -> None:
        respx.get("http://prometheus.test:9090/api/v1/query").mock(
            side_effect=_cost_prometheus(
                httpx.Response(503), httpx.Response(200, json=_prom_response(_prom_scalar(1.5)))
            )
        )

        result = await _collect_claude_cost(7)

        assert result["by_app"] == {"sre-agent": 1.5}
        assert result.get("missing") == ["LLM gateway"]

    @respx.mock
    async def test_both_fail_raises(self, mock_settings: Any) -> None:
        respx.get("http://prometheus.test:9090/api/v1/query").mock(return_value=httpx.Response(503))

        with pytest.raises(httpx.HTTPStatusError):
            await _collect_claude_cost(7)


def _loki_vector(entries: dict[str, float]) -> dict[str, object]:
    """Build a Loki instant query vector response."""
    return {
        "status": "success",
        "data": {
            "resultType": "vector",
            "result": [
                {"metric": {"service_name": name}, "value": [1708300000, str(val)]} for name, val in entries.items()
            ],
        },
    }


def _loki_stream(service: str, lines: list[str]) -> dict[str, object]:
    """Build a Loki query_range stream response."""
    return {
        "status": "success",
        "data": {
            "resultType": "streams",
            "result": [
                {
                    "stream": {"service_name": service, "detected_level": "error"},
                    "values": [["1708300000000000000", line] for line in lines],
                }
            ],
        },
    }


def _range_router(samples: dict[str, str]) -> Any:
    """A query_range mock: each service's sample line for a log query, an empty matrix for the timeline query."""

    def answer(request: httpx.Request) -> httpx.Response:
        query = request.url.params["query"]
        if "count_over_time" in query:
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "matrix", "result": []}})
        service = query.split('service_name="')[1].split('"')[0]
        return httpx.Response(200, json=_loki_stream(service, [samples[service]]))

    return answer


class TestCollectLokiErrors:
    @respx.mock
    async def test_success_with_previous_period(self, mock_settings: Any) -> None:
        """Current + previous period queries both succeed."""
        # Two instant queries (current, previous) + sample queries for top-5
        respx.get("http://loki.test:3100/loki/api/v1/query").mock(
            side_effect=[
                httpx.Response(200, json=_loki_vector({"traefik": 85, "jellyfin": 10})),
                httpx.Response(200, json=_loki_vector({"traefik": 60, "jellyfin": 15})),
            ]
        )
        # Error sample queries (one per top-5 service, 2 services here) and the timeline query
        respx.get("http://loki.test:3100/loki/api/v1/query_range").mock(
            side_effect=_range_router({"traefik": "502 Bad Gateway", "jellyfin": "connection refused"})
        )

        result = await _collect_loki_errors(7)

        assert result is not None
        assert result["errors_by_service"] == {"traefik": 85, "jellyfin": 10}
        assert result["total_errors"] == 95
        assert result.get("previous_total_errors") == 75
        assert result.get("error_samples", {}).get("traefik") == "502 Bad Gateway"

    @respx.mock
    async def test_normalizes_duplicate_service_names(self, mock_settings: Any) -> None:
        """node_exporter and node-exporter should merge."""
        respx.get("http://loki.test:3100/loki/api/v1/query").mock(
            side_effect=[
                httpx.Response(200, json=_loki_vector({"node_exporter": 500, "node-exporter": 14})),
                httpx.Response(200, json=_loki_vector({})),
            ]
        )
        respx.get("http://loki.test:3100/loki/api/v1/query_range").mock(
            side_effect=_range_router({"node_exporter": "scrape failed"})
        )

        result = await _collect_loki_errors(7)

        assert result is not None
        # Merged under the higher-count name
        assert "node_exporter" in result["errors_by_service"]
        assert result["errors_by_service"]["node_exporter"] == 514
        assert "node-exporter" not in result["errors_by_service"]

    @respx.mock
    async def test_previous_period_failure_graceful(self, mock_settings: Any) -> None:
        """Previous period query failure doesn't crash — just omits comparison."""
        respx.get("http://loki.test:3100/loki/api/v1/query").mock(
            side_effect=[
                httpx.Response(200, json=_loki_vector({"traefik": 85})),
                httpx.Response(503),  # previous period fails
            ]
        )
        respx.get("http://loki.test:3100/loki/api/v1/query_range").mock(side_effect=_range_router({"traefik": "error"}))

        result = await _collect_loki_errors(7)

        assert result is not None
        assert result["total_errors"] == 85
        assert result.get("previous_total_errors") is None

    async def test_loki_not_configured(self, mock_settings: Any) -> None:
        mock_settings.loki_url = ""
        result = await _collect_loki_errors(7)
        assert result is None


def _loki_matrix(series: dict[str, list[tuple[float, int]]]) -> dict[str, object]:
    """Build a Loki range-query matrix response: per service, (stamp in seconds, count) points."""
    return {
        "status": "success",
        "data": {
            "resultType": "matrix",
            "result": [
                {"metric": {"service_name": name}, "values": [[stamp, str(count)] for stamp, count in points]}
                for name, points in series.items()
            ],
        },
    }


def _ceil_hour(seconds: float) -> float:
    return math.ceil(seconds / 3600) * 3600


class TestCollectLokiTimelines:
    """W7: one hourly range query for the top services gives each its timeline."""

    @staticmethod
    def _loki(
        current: dict[str, float],
        previous: dict[str, float],
        timeline: Any,
        seen: list[httpx.Request],
    ) -> None:
        respx.get("http://loki.test:3100/loki/api/v1/query").mock(
            side_effect=[
                httpx.Response(200, json=_loki_vector(current)),
                httpx.Response(200, json=_loki_vector(previous)),
            ]
        )

        def range_query(request: httpx.Request) -> httpx.Response:
            if "count_over_time" in request.url.params["query"]:
                seen.append(request)
                return timeline(request) if callable(timeline) else timeline
            return httpx.Response(200, json=_loki_stream("x", ["boom"]))

        respx.get("http://loki.test:3100/loki/api/v1/query_range").mock(side_effect=range_query)

    @respx.mock
    async def test_query_and_hourly_series(self, mock_settings: Any) -> None:
        """Loki stamps each point at the end of its hour, on the clock hour, so the last one lies after the end."""
        seen: list[httpx.Request] = []

        def timeline(request: httpx.Request) -> httpx.Response:
            end = int(request.url.params["end"]) / 1e9
            last = _ceil_hour(end)
            return httpx.Response(
                200,
                json=_loki_matrix(
                    {
                        "mikrotik_exporter": [
                            (last - 169 * 3600, 99),  # the hour before the window: dropped
                            (last - 167 * 3600, 1),  # the first hour of the window
                            (last - 24 * 3600, 3),
                            (last, 7),  # the hour the report runs in
                        ],
                        "a.b": [(last - 3600, 2)],
                    }
                ),
            )

        self._loki({"mikrotik_exporter": 11, "a.b": 2}, {"mikrotik_exporter": 11, "a.b": 2}, timeline, seen)
        result = await _collect_loki_errors(7)

        assert result is not None
        assert len(seen) == 1
        params = seen[0].url.params
        assert params["query"] == (
            'sum by (service_name) (count_over_time({detected_level=~"error|critical", '
            'service_name=~"mikrotik[-_]exporter|a\\\\.b"}[1h]))'
        )
        assert params["step"] == "1h"
        assert int(params["end"]) - int(params["start"]) == 7 * 86400 * 10**9
        timelines = result.get("timelines")
        assert timelines is not None
        series = timelines["mikrotik_exporter"]
        assert len(series) == 168
        assert (series[0], series[-25], series[-1], sum(series)) == (1, 3, 7, 11)
        assert timelines["a.b"][-2] == 2
        # The query is asked on whole hours, ending at the report's end rounded up, so every point Loki returns sits
        # on a clock hour and covers exactly one hour of the timeline, whether or not Loki aligns its steps.
        end = datetime.fromisoformat(result.get("timeline_end", ""))
        assert int(params["end"]) % (3600 * 10**9) == 0
        assert int(params["end"]) // 10**9 == int(_ceil_hour(end.timestamp()))

    @respx.mock
    async def test_unaligned_stamps_map_to_the_same_hours(self, mock_settings: Any) -> None:
        """A Loki that does not align steps stamps points at the query's end, end - 1h, ...: the query's end is on the
        hour, so those are the same hours as an aligning Loki's."""
        seen: list[httpx.Request] = []

        def timeline(request: httpx.Request) -> httpx.Response:
            end = int(request.url.params["end"]) / 1e9
            points = [(end - 168 * 3600, 99), (end - 167 * 3600, 1), (end - 3600, 2), (end, 7)]
            return httpx.Response(200, json=_loki_matrix({"onecli": points}))

        self._loki({"onecli": 10}, {"onecli": 10}, timeline, seen)
        result = await _collect_loki_errors(7)

        assert result is not None
        series = result.get("timelines", {})["onecli"]
        assert (series[0], series[-2], series[-1], sum(series)) == (1, 2, 7, 10)

    @respx.mock
    async def test_hyphen_and_underscore_series_merge(self, mock_settings: Any) -> None:
        seen: list[httpx.Request] = []

        def timeline(request: httpx.Request) -> httpx.Response:
            last = _ceil_hour(int(request.url.params["end"]) / 1e9)
            return httpx.Response(200, json=_loki_matrix({"node_exporter": [(last, 5)], "node-exporter": [(last, 2)]}))

        self._loki({"node_exporter": 500, "node-exporter": 14}, {}, timeline, seen)
        result = await _collect_loki_errors(7)

        assert result is not None
        assert "node[-_]exporter" in seen[0].url.params["query"]
        assert result.get("timelines", {})["node_exporter"][-1] == 7

    @respx.mock
    async def test_top_five_plus_new_sources(self, mock_settings: Any) -> None:
        seen: list[httpx.Request] = []
        current = {"s1": 900, "s2": 800, "s3": 700, "s4": 600, "s5": 500, "old": 400, "fresh": 50, "tiny": 9}
        previous = {"s1": 900, "s2": 800, "s3": 700, "s4": 600, "s5": 500, "old": 400}
        self._loki(current, previous, httpx.Response(200, json=_loki_matrix({})), seen)
        result = await _collect_loki_errors(7)

        assert result is not None
        regex = seen[0].url.params["query"].split('service_name=~"')[1].split('"')[0]
        assert regex.split("|") == ["s1", "s2", "s3", "s4", "s5", "fresh"]
        # A service Loki returned nothing for gets an empty timeline.
        assert result.get("timelines", {})["fresh"] == [0] * 168

    @respx.mock
    async def test_range_query_failure_keeps_the_counts(self, mock_settings: Any) -> None:
        seen: list[httpx.Request] = []
        self._loki({"traefik": 85}, {"traefik": 60}, httpx.Response(503), seen)
        result = await _collect_loki_errors(7)

        assert result is not None
        assert result["errors_by_service"] == {"traefik": 85}
        assert result.get("previous_total_errors") == 60
        assert result.get("error_samples") == {"traefik": "boom"}
        assert "timelines" not in result
        assert "timeline_end" not in result

    def test_service_regex_escapes_for_regex_and_the_logql_string(self) -> None:
        assert _service_regex(["node-exporter", "a.b", 'we"ird', "x+y"]) == (
            'node[-_]exporter|a\\\\.b|we\\"ird|x\\\\+y'
        )


class TestCollectBackupHealth:
    @respx.mock
    async def test_success(self, mock_settings: Any) -> None:
        now_ts = int(__import__("datetime").datetime.now(__import__("datetime").UTC).timestamp())
        respx.get("https://pbs.test:8007/api2/json/status/datastore-usage").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "store": "backups",
                            "total": 2 * 1024**4,
                            "used": 1024**4,
                            "avail": 1024**4,
                        }
                    ]
                },
            )
        )
        respx.get("https://pbs.test:8007/api2/json/admin/datastore/backups/groups").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "backup-type": "vm",
                            "backup-id": "100",
                            "last-backup": now_ts - 3600,
                            "backup-count": 10,
                        },
                        {
                            "backup-type": "ct",
                            "backup-id": "200",
                            "last-backup": now_ts - 172800,
                            "backup-count": 5,
                        },
                    ]
                },
            )
        )

        result = await _collect_backup_health(7)

        assert result is not None
        assert len(result["datastores"]) == 1
        assert result["datastores"][0]["store"] == "backups"
        assert result["datastores"][0]["usage_percent"] == 50.0
        assert result["total_count"] == 2
        assert result["stale_count"] == 1  # ct/200 is >24h old

    async def test_pbs_not_configured(self, mock_settings: Any) -> None:
        mock_settings.pbs_url = ""
        result = await _collect_backup_health(7)
        assert result is None

    @respx.mock
    async def test_pbs_down_raises(self, mock_settings: Any) -> None:
        respx.get("https://pbs.test:8007/api2/json/status/datastore-usage").mock(return_value=httpx.Response(503))

        with pytest.raises(httpx.HTTPStatusError):
            await _collect_backup_health(7)


# ---------------------------------------------------------------------------
# collect_report_data tests
# ---------------------------------------------------------------------------


class TestCollectReportData:
    @respx.mock
    async def test_graceful_degradation_all_down(self, mock_settings: Any) -> None:
        """When all services are unreachable, collectors return None instead of crashing."""
        respx.get("http://grafana.test:3000/api/v1/provisioning/alert-rules").mock(return_value=httpx.Response(503))
        respx.get("http://prometheus.test:9090/api/v1/query").mock(return_value=httpx.Response(503))
        respx.get("http://loki.test:3100/loki/api/v1/query").mock(return_value=httpx.Response(503))
        respx.get("https://pbs.test:8007/api2/json/status/datastore-usage").mock(return_value=httpx.Response(503))

        data = await collect_report_data(7)

        # All should be None due to failures, not crash
        assert set(data) == {
            "alerts", "slo_status", "cost", "loki_errors", "backup_health", "storage", "image_updates", "spindowns",
            "power", "traffic",
        }  # fmt: skip
        assert data["alerts"] is None
        assert data["slo_status"] is None
        assert data["cost"] is None
        assert data["loki_errors"] is None
        assert data["backup_health"] is None
        assert data["traffic"] is None
        assert data["storage"] is None
        assert data["image_updates"] is None
        assert data["spindowns"] is None
        assert data["power"] is None


# ---------------------------------------------------------------------------
# generate_report end-to-end
# ---------------------------------------------------------------------------


def _mock_backends_up() -> None:
    """Every backend answers: one firing fault alert, flat Prometheus values, no log errors, no backups."""
    respx.get("http://grafana.test:3000/api/v1/provisioning/alert-rules").mock(
        return_value=httpx.Response(200, json=[{"uid": "1"}, {"uid": "2"}])
    )
    respx.get("http://grafana.test:3000/api/alertmanager/grafana/api/v2/alerts/groups").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "alerts": [
                        {"labels": {"alertname": "HighCPU"}, "status": {"state": "active"}},
                        {"labels": {"alertname": "Container image stale"}, "status": {"state": "active"}},
                    ]
                }
            ],
        )
    )
    respx.get("http://prometheus.test:9090/api/v1/query").mock(
        return_value=httpx.Response(200, json=_prom_response(_prom_scalar(1.0)))
    )
    respx.get("http://loki.test:3100/loki/api/v1/query").mock(
        return_value=httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": []}})
    )
    respx.get("https://pbs.test:8007/api2/json/status/datastore-usage").mock(
        return_value=httpx.Response(200, json={"data": []})
    )


def _mock_backends_down() -> None:
    respx.get("http://grafana.test:3000/api/v1/provisioning/alert-rules").mock(return_value=httpx.Response(503))
    respx.get("http://prometheus.test:9090/api/v1/query").mock(return_value=httpx.Response(503))
    respx.get("http://loki.test:3100/loki/api/v1/query").mock(return_value=httpx.Response(503))
    respx.get("https://pbs.test:8007/api2/json/status/datastore-usage").mock(return_value=httpx.Response(503))


def _fake_llm(content: str) -> MagicMock:
    """A ChatOpenAI stand-in whose ainvoke answers *content* and records the messages it was sent."""
    response = MagicMock()
    response.content = content
    llm = MagicMock()
    llm.ainvoke = AsyncMock(return_value=response)
    return llm


class TestGenerateReport:
    @respx.mock
    async def test_full_report_generation(self, mock_settings: Any) -> None:
        """Full pipeline: the LLM's JSON becomes the Needs you list; the subject and both bodies follow."""
        _mock_backends_up()
        items = [{"title": "HighCPU is firing on the media VM.", "action": "Check what is using the CPU."}]
        llm = _fake_llm(json.dumps(items))
        with patch("src.agent.llm.ChatOpenAI", return_value=llm):
            result = await generate_report(7)

        assert isinstance(result, GeneratedReport)
        assert result.subject.endswith(": 1 thing")
        assert result.subject.startswith("Week ")
        assert result.markdown.startswith("# 1 thing")
        assert "HighCPU is firing on the media VM." in result.markdown
        # The Grafana image alert is not shown: the Image updates section reads the exporter instead.
        assert "image update pending" not in result.markdown
        assert "Container image stale" not in result.markdown
        assert result.html.startswith("<!DOCTYPE html>")
        assert "HighCPU is firing on the media VM." in result.html
        # The LLM gets the compact input, without the image-update alert.
        prompt = llm.ainvoke.await_args.args[0][1].content
        assert '"HighCPU": 1' in prompt
        assert "Container image stale" not in prompt
        assert "JSON" in prompt

    @respx.mock
    async def test_llm_garbage_falls_back_to_rules(self, mock_settings: Any) -> None:
        _mock_backends_up()
        with patch("src.agent.llm.ChatOpenAI", return_value=_fake_llm("All good this week!")):
            result = await generate_report(7)

        assert "Grafana alert firing: HighCPU." in result.markdown
        assert "Claude could not write this list; it comes from fixed rules." in result.markdown
        assert result.subject.endswith(": 1 thing")

    @respx.mock
    async def test_llm_failure_falls_back_to_rules(self, mock_settings: Any) -> None:
        _mock_backends_up()
        llm = MagicMock()
        llm.ainvoke = AsyncMock(side_effect=ValueError("bad request"))
        with patch("src.agent.llm.ChatOpenAI", return_value=llm):
            result = await generate_report(7)

        assert "Grafana alert firing: HighCPU." in result.markdown
        assert "fixed rules" in result.html

    @respx.mock
    async def test_report_with_all_services_down(self, mock_settings: Any) -> None:
        """Even when all APIs fail, a report is still produced, and says what is missing."""
        _mock_backends_down()
        with patch("src.agent.llm.ChatOpenAI", return_value=_fake_llm("[]")):
            result = await generate_report(7)

        assert result.markdown.startswith("# Nothing needs you")
        assert result.subject.endswith(": nothing needs you")
        assert "No data: Loki did not answer or is not configured." in result.markdown
        assert "No data: Prometheus did not answer." in result.markdown

    @respx.mock
    async def test_archives_the_text_body_and_the_data(self, mock_settings: Any) -> None:
        _mock_backends_up()
        with (
            patch("src.agent.llm.ChatOpenAI", return_value=_fake_llm("[]")),
            patch("src.report.generator._archive_report") as archive,
        ):
            result = await generate_report(7)

        data, text = archive.call_args.args
        assert text == result.markdown
        assert data["needs_you"] == []
        assert data["needs_you_source"] == "claude"
        assert data["alerts"]["active_alerts"] == 2


class TestScheduledJob:
    async def test_job_sends_the_reports_subject(self, mock_settings: Any) -> None:
        import src.report.scheduler as sched_mod

        report = GeneratedReport(markdown="# x", html="<p>x</p>", subject="Week 50: nothing needs you")
        with (
            patch.object(sched_mod, "generate_report", AsyncMock(return_value=report)) as generate,
            patch.object(sched_mod, "send_report_email", return_value=True) as send,
        ):
            await sched_mod._scheduled_report_job()

        assert generate.await_args.kwargs == {"max_narrative_retry_seconds": 21_600}
        send.assert_called_once_with("# x", "<p>x</p>", "Week 50: nothing needs you")


class TestPreviewScript:
    async def test_writes_both_files_and_sends_nothing(
        self, mock_settings: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from scripts import run_report

        report = GeneratedReport(markdown="# Nothing needs you", html="<!DOCTYPE html><p>x</p>", subject="Week 50: x")
        with (
            patch.object(run_report, "generate_report", AsyncMock(return_value=report)),
            patch("src.report.email.smtplib.SMTP") as smtp,
        ):
            code = await run_report.main(["--preview", str(tmp_path)])

        assert code == 0
        smtp.assert_not_called()
        assert (tmp_path / "report-preview.html").read_text() == report.html
        assert (tmp_path / "report-preview.txt").read_text() == report.markdown
        out = capsys.readouterr().out
        assert "Week 50: x" in out
        assert "report-preview.html" in out

    async def test_without_preview_prints_the_text(
        self, mock_settings: Any, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from scripts import run_report

        report = GeneratedReport(markdown="# Nothing needs you", html="<p>x</p>", subject="Week 50: x")
        with patch.object(run_report, "generate_report", AsyncMock(return_value=report)):
            code = await run_report.main([])

        assert code == 0
        assert capsys.readouterr().out.strip() == "# Nothing needs you"

    async def test_failure_exits_1(self, mock_settings: Any, capsys: pytest.CaptureFixture[str]) -> None:
        from scripts import run_report

        with patch.object(run_report, "generate_report", AsyncMock(side_effect=RuntimeError("boom"))):
            code = await run_report.main([])

        assert code == 1
        assert "boom" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Email tests
# ---------------------------------------------------------------------------


class TestSendReportEmail:
    def test_send_success_html(self, mock_settings: Any) -> None:
        """HTML email is sent as multipart/alternative."""
        with patch("src.report.email.smtplib.SMTP") as mock_smtp_cls:
            mock_server = MagicMock()
            mock_smtp_cls.return_value.__enter__ = MagicMock(return_value=mock_server)
            mock_smtp_cls.return_value.__exit__ = MagicMock(return_value=False)

            result = send_report_email("# Test Report", "<h1>Test Report</h1>")

        assert result is True
        mock_server.starttls.assert_called_once()
        mock_server.login.assert_called_once_with("test@test.com", "test-password")
        mock_server.send_message.assert_called_once()
        sent_msg = mock_server.send_message.call_args[0][0]
        assert sent_msg.get_content_type() == "multipart/alternative"
        assert sent_msg["From"] == "SRE agent <test@test.com>"
        assert sent_msg["Subject"] == "[SRE] SRE agent — Weekly Reliability Report"

    def test_subject_gets_the_sre_prefix_once(self, mock_settings: Any) -> None:
        """Every SRE agent email's subject starts with [SRE], and an already-prefixed one is not doubled."""
        with patch("src.report.email.smtplib.SMTP") as mock_smtp_cls:
            mock_server = MagicMock()
            mock_smtp_cls.return_value.__enter__ = MagicMock(return_value=mock_server)
            mock_smtp_cls.return_value.__exit__ = MagicMock(return_value=False)
            assert send_report_email("x", "<p>x</p>", "Upgrades this week: 1 to approve")
            assert send_report_email("x", "<p>x</p>", "[SRE] Security fix: traefik")
        subjects = [c[0][0]["Subject"] for c in mock_server.send_message.call_args_list]
        assert subjects == ["[SRE] Upgrades this week: 1 to approve", "[SRE] Security fix: traefik"]

    def test_send_success_plain_only(self, mock_settings: Any) -> None:
        """Plain-text fallback when no HTML provided."""
        with patch("src.report.email.smtplib.SMTP") as mock_smtp_cls:
            mock_server = MagicMock()
            mock_smtp_cls.return_value.__enter__ = MagicMock(return_value=mock_server)
            mock_smtp_cls.return_value.__exit__ = MagicMock(return_value=False)

            result = send_report_email("# Test Report")

        assert result is True
        mock_server.send_message.assert_called_once()

    def test_send_failure(self, mock_settings: Any) -> None:
        with patch("src.report.email.smtplib.SMTP") as mock_smtp_cls:
            mock_smtp_cls.return_value.__enter__ = MagicMock(side_effect=ConnectionError("SMTP down"))

            result = send_report_email("# Test Report")

        assert result is False

    def test_not_configured(self, mock_settings: Any) -> None:
        mock_settings.smtp_host = ""
        result = send_report_email("# Test Report")
        assert result is False


# ---------------------------------------------------------------------------
# Scheduler tests
# ---------------------------------------------------------------------------


class TestScheduler:
    async def test_start_stop_with_cron(self, mock_settings: Any) -> None:
        import src.report.scheduler as sched_mod

        mock_settings.report_schedule_cron = "0 8 * * 1"
        start_scheduler()
        assert sched_mod._scheduler is not None
        stop_scheduler()
        assert sched_mod._scheduler is None

    async def test_start_without_cron_is_noop(self, mock_settings: Any) -> None:
        import src.report.scheduler as sched_mod

        # Ensure clean state
        stop_scheduler()
        mock_settings.report_schedule_cron = ""
        start_scheduler()
        assert sched_mod._scheduler is None


# ---------------------------------------------------------------------------
# API endpoint tests
# ---------------------------------------------------------------------------


class TestReportEndpoint:
    @respx.mock
    def test_post_report(self, mock_settings: Any) -> None:
        """Test the /report endpoint via TestClient."""
        # Mock all external APIs
        respx.get("http://grafana.test:3000/api/v1/provisioning/alert-rules").mock(
            return_value=httpx.Response(200, json=[])
        )
        respx.get("http://grafana.test:3000/api/alertmanager/grafana/api/v2/alerts/groups").mock(
            return_value=httpx.Response(200, json=[])
        )
        respx.get("http://prometheus.test:9090/api/v1/query").mock(
            return_value=httpx.Response(200, json=_prom_response(_prom_scalar(0.0)))
        )
        respx.get("http://loki.test:3100/loki/api/v1/query").mock(
            return_value=httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": []}})
        )
        respx.get("https://pbs.test:8007/api2/json/status/datastore-usage").mock(
            return_value=httpx.Response(200, json={"data": []})
        )
        # Mock health endpoints for lifespan
        respx.get("http://prometheus.test:9090/-/healthy").mock(return_value=httpx.Response(200))
        respx.get("http://grafana.test:3000/api/health").mock(return_value=httpx.Response(200))

        with (
            patch("src.agent.llm.ChatOpenAI") as mock_llm_cls,
            patch("src.api.main.build_agent") as mock_build,
        ):
            mock_build.return_value = MagicMock()
            mock_llm_cls.return_value = _fake_llm("[]")

            # Disable email for this test
            mock_settings.smtp_host = ""

            from fastapi.testclient import TestClient

            from src.api.main import app

            with TestClient(app) as client:
                resp = client.post("/report", json={"lookback_days": 7})

            assert resp.status_code == 200
            body = resp.json()
            assert "report" in body
            assert body["report"].startswith("# Nothing needs you")
            assert body["emailed"] is False
            assert "timestamp" in body

            # Emailed from the endpoint, the report carries its own subject, as the scheduled one does.
            with (
                patch("src.api.main.is_email_configured", return_value=True),
                patch("src.api.main.send_report_email", return_value=True) as send,
                TestClient(app) as client,
            ):
                resp = client.post("/report", json={"lookback_days": 7})

            assert resp.json()["emailed"] is True
            assert send.call_args.kwargs.get("subject", "").startswith("Week ")
