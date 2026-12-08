"""Cloudflare Web Analytics counts into Loki every 3 hours, for the Site visitors dashboard (W11, John 2026-12-08).

One Loki line per configured site per finished 3-hour UTC window, stamped at the window's start:
``{service_name="cloudflare-analytics", site="blog"}`` with ``page_loads=3 visits=2 sampled=false host=...``.
The newest line in Loki is the watermark, so a rerun pushes nothing twice; the first run backfills 6 days (Loki
refuses lines older than a week).
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx

from src.report.cloudflare import GRAPHQL_URL
from src.report.cloudflare_export import (
    BACKFILL,
    STREAM,
    WINDOW,
    export_cloudflare,
    windows_to_export,
)

TOKEN = "cf-test-token"
ACCOUNT = "a" * 32
LOKI = "http://loki.test:3100"
QUERY_RANGE = f"{LOKI}/loki/api/v1/query_range"
PUSH = f"{LOKI}/loki/api/v1/push"
# Tuesday 8 December 2026, 15:25 UTC: the newest finished window is 12:00-15:00.
NOW = datetime(2026, 12, 8, 15, 25, tzinfo=UTC)


def at(day: int, hour: int) -> datetime:
    return datetime(2026, 12, day, hour, tzinfo=UTC)


def ns(moment: datetime) -> int:
    return int(moment.timestamp()) * 10**9


@pytest.fixture
def cf_settings(mock_settings: Any) -> Any:
    mock_settings.cloudflare_analytics_token = TOKEN
    mock_settings.cloudflare_account_id = ACCOUNT
    mock_settings.report_cloudflare_hosts = "blog=johnmathews.is, parkahead.eu"
    mock_settings.loki_url = LOKI
    return mock_settings


def loki_newest(moment: datetime | None) -> httpx.Response:
    """A query_range answer whose newest line is stamped ``moment`` (None: no line in the last week)."""
    result = []
    if moment is not None:
        result = [{"stream": {"site": "blog"}, "values": [[str(ns(moment)), "page_loads=0"]]}]
    return httpx.Response(200, json={"status": "success", "data": {"resultType": "streams", "result": result}})


def hourly(rows: list[tuple[str, datetime, int, int]], interval: float = 1) -> dict[str, Any]:
    groups = [
        {
            "count": loads,
            "sum": {"visits": visits},
            "avg": {"sampleInterval": interval},
            "dimensions": {"requestHost": host, "datetimeHour": hour.strftime("%Y-%m-%dT%H:%M:%SZ")},
        }
        for host, hour, loads, visits in rows
    ]
    return {"data": {"viewer": {"accounts": [{"rumPageloadEventsAdaptiveGroups": groups}]}}, "errors": None}


def pushed(route: respx.Route) -> dict[tuple[str, int], str]:
    """Every pushed line by (site, timestamp ns)."""
    out: dict[tuple[str, int], str] = {}
    for call in route.calls:
        body = json.loads(call.request.content)
        for stream in body["streams"]:
            assert stream["stream"]["service_name"] == STREAM
            for ts, line in stream["values"]:
                out[(stream["stream"]["site"], int(ts))] = line
    return out


class TestWindows:
    def test_after_the_watermark_up_to_the_newest_finished_window(self) -> None:
        starts = windows_to_export(at(8, 6), NOW)
        assert starts == [at(8, 9), at(8, 12)]

    def test_a_window_is_not_finished_until_15_minutes_after_its_end(self) -> None:
        assert windows_to_export(at(8, 12), NOW) == []
        assert windows_to_export(at(8, 9), datetime(2026, 12, 8, 15, 10, tzinfo=UTC)) == []

    def test_the_first_run_backfills_six_days_on_window_boundaries(self) -> None:
        starts = windows_to_export(None, NOW)
        assert starts[0] == at(2, 18)
        assert starts[-1] == at(8, 12)
        assert all(b - a == WINDOW for a, b in zip(starts, starts[1:], strict=False))
        assert NOW - starts[0] <= BACKFILL
        assert timedelta(days=7) > BACKFILL

    def test_a_watermark_older_than_the_backfill_is_ignored(self) -> None:
        assert windows_to_export(at(1, 0), NOW) == windows_to_export(None, NOW)


class TestExport:
    @respx.mock
    async def test_pushes_one_line_per_site_per_window(self, cf_settings: Any) -> None:
        respx.get(QUERY_RANGE).mock(return_value=loki_newest(at(8, 6)))
        cf = respx.post(GRAPHQL_URL).mock(
            return_value=httpx.Response(
                200,
                json=hourly(
                    [
                        ("johnmathews.is", at(8, 10), 3, 2),
                        ("johnmathews.is", at(8, 11), 1, 1),
                        ("parkahead.eu", at(8, 13), 4, 4),
                        ("python-blog.johnmathews.is", at(8, 13), 9, 9),
                    ]
                ),
            )
        )
        push = respx.post(PUSH).mock(return_value=httpx.Response(204))
        result = await export_cloudflare(now=NOW)
        assert (result.state, result.windows) == ("ok", 2)
        lines = pushed(push)
        assert lines == {
            ("blog", ns(at(8, 9))): "page_loads=4 visits=3 sampled=false host=johnmathews.is",
            ("parkahead", ns(at(8, 9))): "page_loads=0 visits=0 sampled=false host=parkahead.eu",
            ("blog", ns(at(8, 12))): "page_loads=0 visits=0 sampled=false host=johnmathews.is",
            ("parkahead", ns(at(8, 12))): "page_loads=4 visits=4 sampled=false host=parkahead.eu",
        }
        # One query for the day, from the first window's start to the last one's end, both hosts, by hour.
        assert cf.call_count == 1
        sent = json.loads(cf.calls[0].request.content)
        assert sent["variables"] == {
            "a": ACCOUNT,
            "s": "2026-12-08T09:00:00Z",
            "e": "2026-12-08T15:00:00Z",
            "h": ["johnmathews.is", "parkahead.eu"],
        }
        assert "datetimeHour" in sent["query"]
        assert cf.calls[0].request.headers["Authorization"] == f"Bearer {TOKEN}"

    @respx.mock
    async def test_one_query_per_utc_day(self, cf_settings: Any) -> None:
        respx.get(QUERY_RANGE).mock(return_value=loki_newest(at(7, 15)))
        cf = respx.post(GRAPHQL_URL).mock(return_value=httpx.Response(200, json=hourly([])))
        push = respx.post(PUSH).mock(return_value=httpx.Response(204))
        result = await export_cloudflare(now=NOW)
        assert result.windows == 7  # 7 Dec 18, 21; 8 Dec 0, 3, 6, 9, 12
        days = [json.loads(c.request.content)["variables"] for c in cf.calls]
        assert [(d["s"], d["e"]) for d in days] == [
            ("2026-12-07T18:00:00Z", "2026-12-08T00:00:00Z"),
            ("2026-12-08T00:00:00Z", "2026-12-08T15:00:00Z"),
        ]
        assert len(pushed(push)) == 14

    @respx.mock
    async def test_a_sampled_hour_marks_its_window(self, cf_settings: Any) -> None:
        respx.get(QUERY_RANGE).mock(return_value=loki_newest(at(8, 9)))
        respx.post(GRAPHQL_URL).mock(
            return_value=httpx.Response(200, json=hourly([("parkahead.eu", at(8, 12), 10, 10)], interval=10))
        )
        push = respx.post(PUSH).mock(return_value=httpx.Response(204))
        await export_cloudflare(now=NOW)
        assert pushed(push)[("parkahead", ns(at(8, 12)))] == "page_loads=10 visits=10 sampled=true host=parkahead.eu"

    @respx.mock
    async def test_nothing_new_pushes_nothing(self, cf_settings: Any) -> None:
        respx.get(QUERY_RANGE).mock(return_value=loki_newest(at(8, 12)))
        cf = respx.post(GRAPHQL_URL)
        push = respx.post(PUSH)
        result = await export_cloudflare(now=NOW)
        assert (result.state, result.windows) == ("ok", 0)
        assert (cf.call_count, push.call_count) == (0, 0)

    @respx.mock
    async def test_the_watermark_query_reads_only_this_stream(self, cf_settings: Any) -> None:
        loki = respx.get(QUERY_RANGE).mock(return_value=loki_newest(at(8, 12)))
        await export_cloudflare(now=NOW)
        params = loki.calls[0].request.url.params
        assert params["query"] == f'{{service_name="{STREAM}"}}'
        assert (params["direction"], params["limit"]) == ("backward", "1")

    @respx.mock
    async def test_an_empty_loki_backfills(self, cf_settings: Any) -> None:
        respx.get(QUERY_RANGE).mock(return_value=loki_newest(None))
        respx.post(GRAPHQL_URL).mock(return_value=httpx.Response(200, json=hourly([])))
        push = respx.post(PUSH).mock(return_value=httpx.Response(204))
        result = await export_cloudflare(now=NOW)
        assert result.windows == len(windows_to_export(None, NOW))
        assert min(ts for _, ts in pushed(push)) == ns(at(2, 18))


class TestHours:
    @respx.mock
    async def test_an_hour_without_a_zone_is_utc(self, cf_settings: Any) -> None:
        respx.get(QUERY_RANGE).mock(return_value=loki_newest(at(8, 9)))
        body = hourly([("parkahead.eu", at(8, 12), 2, 2)])
        body["data"]["viewer"]["accounts"][0]["rumPageloadEventsAdaptiveGroups"][0]["dimensions"]["datetimeHour"] = (
            "2026-12-08T12:00:00"
        )
        respx.post(GRAPHQL_URL).mock(return_value=httpx.Response(200, json=body))
        push = respx.post(PUSH).mock(return_value=httpx.Response(204))
        await export_cloudflare(now=NOW)
        assert pushed(push)[("parkahead", ns(at(8, 12)))].startswith("page_loads=2 ")


class TestFailures:
    @respx.mock
    async def test_an_unreadable_watermark_pushes_nothing(self, cf_settings: Any) -> None:
        """Without the watermark the run cannot tell what Loki holds, and a second line would double a count."""
        respx.get(QUERY_RANGE).mock(return_value=httpx.Response(503))
        cf = respx.post(GRAPHQL_URL)
        push = respx.post(PUSH)
        result = await export_cloudflare(now=NOW)
        assert result.state == "failed"
        assert (cf.call_count, push.call_count) == (0, 0)

    @respx.mock
    async def test_a_failed_day_pushes_nothing(self, cf_settings: Any) -> None:
        """All or nothing: a gap behind the watermark would never be filled."""
        respx.get(QUERY_RANGE).mock(return_value=loki_newest(at(7, 15)))
        respx.post(GRAPHQL_URL).mock(
            side_effect=[httpx.Response(200, json=hourly([])), httpx.Response(200, json={"errors": [{"message": "x"}]})]
        )
        push = respx.post(PUSH)
        result = await export_cloudflare(now=NOW)
        assert result.state == "failed"
        assert push.call_count == 0

    @respx.mock
    async def test_a_refused_push_fails(self, cf_settings: Any) -> None:
        respx.get(QUERY_RANGE).mock(return_value=loki_newest(at(8, 9)))
        respx.post(GRAPHQL_URL).mock(return_value=httpx.Response(200, json=hourly([])))
        respx.post(PUSH).mock(return_value=httpx.Response(400, text="entry too far behind"))
        result = await export_cloudflare(now=NOW)
        assert result.state == "failed"

    @pytest.mark.parametrize(
        "missing", ["cloudflare_analytics_token", "cloudflare_account_id", "report_cloudflare_hosts", "loki_url"]
    )
    async def test_not_configured(self, cf_settings: Any, missing: str) -> None:
        setattr(cf_settings, missing, "")
        result = await export_cloudflare(now=NOW)
        assert result.state == "not_configured"


class TestSchedule:
    @pytest.fixture(autouse=True)
    def _clean(self, cf_settings: Any) -> Any:
        import src.report.scheduler as sched_mod

        cf_settings.report_schedule_cron = ""
        cf_settings.upgrade_advisor_cron = ""
        cf_settings.image_digest_cron = ""
        sched_mod.stop_scheduler()
        yield sched_mod
        sched_mod.stop_scheduler()

    async def test_every_three_hours_in_utc(self, cf_settings: Any, _clean: Any) -> None:
        """Windows end on UTC 3-hour boundaries, so the job keeps UTC whatever USER_TIMEZONE says."""
        cf_settings.cloudflare_export_cron = "20 */3 * * *"
        cf_settings.user_timezone = "Europe/Amsterdam"
        _clean.start_scheduler()
        job = _clean._scheduler.get_job("cloudflare_export")
        assert job is not None
        assert str(job.trigger.timezone) == "UTC"
        fires = []
        moment = NOW
        for _ in range(3):
            moment = job.trigger.get_next_fire_time(None, moment)
            fires.append(moment.strftime("%H:%M"))
            moment += timedelta(minutes=1)
        assert fires == ["18:20", "21:20", "00:20"]  # 15:25 now; each 20 min after a window ends

    async def test_off_without_cloudflare_or_loki(self, cf_settings: Any, _clean: Any) -> None:
        cf_settings.cloudflare_export_cron = "20 */3 * * *"
        cf_settings.loki_url = ""
        _clean.start_scheduler()
        assert _clean._scheduler is None or _clean._scheduler.get_job("cloudflare_export") is None

    async def test_an_empty_cron_turns_it_off(self, cf_settings: Any, _clean: Any) -> None:
        cf_settings.cloudflare_export_cron = ""
        _clean.start_scheduler()
        assert _clean._scheduler is None


class TestJobMetrics:
    async def test_runs_are_counted_by_state(self, cf_settings: Any) -> None:
        from unittest.mock import AsyncMock, patch

        from prometheus_client import REGISTRY

        import src.report.scheduler as sched_mod
        from src.report.cloudflare_export import ExportResult

        def count(status: str) -> float:
            value = REGISTRY.get_sample_value("sre_assistant_cloudflare_export_runs_total", {"status": status})
            return value or 0.0

        before = {s: count(s) for s in ("ok", "failed", "error")}
        with patch("src.report.cloudflare_export.export_cloudflare", AsyncMock(return_value=ExportResult("ok", 2))):
            await sched_mod._scheduled_cloudflare_export_job()
        with patch("src.report.cloudflare_export.export_cloudflare", AsyncMock(return_value=ExportResult("failed"))):
            await sched_mod._scheduled_cloudflare_export_job()
        with patch("src.report.cloudflare_export.export_cloudflare", AsyncMock(side_effect=RuntimeError("boom"))):
            await sched_mod._scheduled_cloudflare_export_job()
        assert {s: count(s) - before[s] for s in before} == {"ok": 1, "failed": 1, "error": 1}
        assert (REGISTRY.get_sample_value("sre_assistant_cloudflare_export_last_success_timestamp") or 0) > 0
