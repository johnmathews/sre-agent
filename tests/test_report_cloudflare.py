"""Cloudflare Web Analytics in the weekly email (``src/report/cloudflare.py``): a fake GraphQL API, the per-day sums,
the failure paths and the rows as the email shows them.

The fake API answers from recorded per-day groups (the shape the live API returned on 2026-12-08). The private root
domain never appears here: the Traefik-counted hosts are ``example.com`` ones.
"""

import html
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import respx

from src.config import site_label
from src.report.cloudflare import (
    GRAPHQL_URL,
    QUERY,
    QUERY_TIMEOUT_SECONDS,
    CloudflareTraffic,
    collect_cloudflare,
    day_windows,
    merge_traffic,
)
from src.report.render import CountryCount, TrafficData, TrafficSite, build_view, render_html, render_text

TOKEN = "cf-test-token-never-logged-7d1e"
ACCOUNT = "0123456789abcdef0123456789abcdef"
BLOG = "python-blog.johnmathews.is"
PARK = "parkahead.eu"
END = datetime(2026, 12, 15, 19, 0, tzinfo=UTC)
START = END - timedelta(days=14)


def group(host: str, count: int, visits: int, interval: float = 1.0) -> dict[str, object]:
    return {
        "count": count,
        "sum": {"visits": visits},
        "avg": {"sampleInterval": interval},
        "dimensions": {"requestHost": host},
    }


# Day 0 is the oldest of the 14 (the first day of last week); days 7-13 are the report's week.
# Last week: the blog 42 loads / 42 visits, two days sampled at 1 in 10 (as the live API answered on 2026-12-08).
# This week: the blog 18 / 18 over five days, plus hosts that are not configured (localhost, two Traefik-counted ones).
DAYS: dict[int, list[dict[str, object]]] = {
    1: [group(BLOG, 20, 20, 10.0)],
    4: [group(BLOG, 10, 10, 10.0)],
    5: [group(BLOG, 10, 10, 10.0), group("localhost", 3, 3)],
    6: [group(BLOG, 2, 2)],
    7: [group(BLOG, 2, 2)],
    8: [group(BLOG, 2, 2)],
    9: [group(BLOG, 6, 6)],
    11: [group(BLOG, 4, 3)],
    13: [
        group("immich.example.com", 2, 1),
        group(BLOG, 4, 5),
        group("localhost", 4, 4),
        group("apps.example.com", 1, 1),
    ],
}


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def fake_cloudflare(days: dict[int, list[dict[str, object]]]) -> Any:
    """Answer each per-day query from ``days``, keyed by the day's index from ``START``."""

    def handler(request: httpx.Request) -> httpx.Response:
        variables = json.loads(request.content)["variables"]
        start = datetime.fromisoformat(variables["s"].replace("Z", "+00:00"))
        index = round((start - START) / timedelta(days=1))
        groups = days.get(index, [])
        body = {"data": {"viewer": {"accounts": [{"rumPageloadEventsAdaptiveGroups": groups}]}}, "errors": None}
        return httpx.Response(200, json=body)

    return handler


@pytest.fixture
def cf_settings(mock_settings: Any) -> Any:
    mock_settings.cloudflare_analytics_token = TOKEN
    mock_settings.cloudflare_account_id = ACCOUNT
    mock_settings.report_cloudflare_hosts = f"{BLOG}, {PARK}"
    return mock_settings


def _rows(result: CloudflareTraffic) -> dict[str, tuple[int, int, int | None, bool, bool]]:
    return {
        s.site: (s.visitors, s.page_loads, s.visitors_last_week, s.estimated, s.last_week_estimated)
        for s in result.sites
    }


# ---------------------------------------------------------------------------
# The queries: one per day, 14 of them, sequential, with the token as Bearer
# ---------------------------------------------------------------------------


class TestQueries:
    def test_day_windows_are_24_hour_slices_ending_at_the_reports_end(self) -> None:
        windows = day_windows(END, 7)
        assert len(windows) == 14
        assert windows[0] == (END - timedelta(days=14), END - timedelta(days=13))
        assert windows[6] == (END - timedelta(days=8), END - timedelta(days=7))
        assert windows[7] == (END - timedelta(days=7), END - timedelta(days=6))
        assert windows[-1] == (END - timedelta(days=1), END)
        for (_, end_a), (start_b, _) in zip(windows, windows[1:], strict=False):
            assert end_a == start_b  # contiguous, no gap and no overlap

    @respx.mock
    async def test_fourteen_posts_one_per_utc_day_with_the_bearer_token(self, cf_settings: Any) -> None:
        route = respx.post(GRAPHQL_URL).mock(side_effect=fake_cloudflare(DAYS))
        result = await collect_cloudflare(7, end=END)
        assert result.state == "ok"
        assert route.call_count == 14
        sent = [json.loads(call.request.content) for call in route.calls]
        assert [(v["variables"]["s"], v["variables"]["e"]) for v in sent] == [
            (_iso(START + timedelta(days=i)), _iso(START + timedelta(days=i + 1))) for i in range(14)
        ]
        assert sent[0]["variables"]["s"] == "2026-12-01T19:00:00Z"
        assert sent[-1]["variables"]["e"] == "2026-12-15T19:00:00Z"
        for call, body in zip(route.calls, sent, strict=True):
            assert call.request.headers["authorization"] == f"Bearer {TOKEN}"
            assert body["query"] == QUERY
            assert body["variables"]["a"] == ACCOUNT
            # Only the configured hosts are asked for, so a day with many other hosts cannot push them past the limit.
            assert body["variables"]["h"] == [BLOG, PARK]
            assert call.request.extensions["timeout"]["read"] == QUERY_TIMEOUT_SECONDS
        assert QUERY_TIMEOUT_SECONDS == 15.0

    def test_the_query_is_the_one_checked_live(self) -> None:
        compact = " ".join(QUERY.split())
        assert "accounts(filter: {accountTag: $a})" in compact
        assert (
            "rumPageloadEventsAdaptiveGroups(limit: 50, "
            "filter: {datetime_geq: $s, datetime_lt: $e, requestHost_in: $h})" in compact
        )
        assert "$h: [string!]" in compact
        assert "count sum { visits } avg { sampleInterval } dimensions { requestHost }" in compact

    @respx.mock
    async def test_the_end_is_cut_to_the_minute(self, cf_settings: Any) -> None:
        route = respx.post(GRAPHQL_URL).mock(side_effect=fake_cloudflare({}))
        _ = await collect_cloudflare(7, end=END + timedelta(seconds=42, microseconds=7))
        assert json.loads(route.calls[-1].request.content)["variables"]["e"] == "2026-12-15T19:00:00Z"

    async def test_never_two_in_flight(self, cf_settings: Any) -> None:
        in_flight = 0
        most = 0
        handler = fake_cloudflare(DAYS)

        async def post(url: str, **kwargs: Any) -> httpx.Response:
            nonlocal in_flight, most
            in_flight += 1
            most = max(most, in_flight)
            await __import__("asyncio").sleep(0)
            in_flight -= 1
            request = httpx.Request("POST", url, json=kwargs["json"], headers=kwargs["headers"])
            response = handler(request)
            response.request = request
            return response

        client = MagicMock()
        client.post = post
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        with patch("src.report.cloudflare.httpx.AsyncClient", return_value=client):
            result = await collect_cloudflare(7, end=END)
        assert result.state == "ok"
        assert most == 1


# ---------------------------------------------------------------------------
# The sums
# ---------------------------------------------------------------------------


class TestSums:
    @respx.mock
    async def test_days_are_summed_per_host_and_week(self, cf_settings: Any) -> None:
        respx.post(GRAPHQL_URL).mock(side_effect=fake_cloudflare(DAYS))
        result = await collect_cloudflare(7, end=END)
        # visits, page loads, last week's visits, this week estimated, last week estimated
        assert _rows(result)["python-blog"] == (18, 18, 42, False, True)

    @respx.mock
    async def test_only_configured_hosts_in_configured_order(self, cf_settings: Any) -> None:
        respx.post(GRAPHQL_URL).mock(side_effect=fake_cloudflare(DAYS))
        result = await collect_cloudflare(7, end=END)
        assert [s.site for s in result.sites] == ["python-blog", "parkahead"]
        assert all(s.source == "cloudflare" for s in result.sites)

    @respx.mock
    async def test_a_configured_host_with_no_data_is_a_zero_row(self, cf_settings: Any) -> None:
        respx.post(GRAPHQL_URL).mock(side_effect=fake_cloudflare(DAYS))
        result = await collect_cloudflare(7, end=END)
        assert _rows(result)["parkahead"] == (0, 0, 0, False, False)

    @respx.mock
    async def test_a_sampled_day_this_week_marks_the_figure_estimated(self, cf_settings: Any) -> None:
        days = {**DAYS, 12: [group(BLOG, 10, 10, 10.0)]}
        respx.post(GRAPHQL_URL).mock(side_effect=fake_cloudflare(days))
        result = await collect_cloudflare(7, end=END)
        assert _rows(result)["python-blog"] == (28, 28, 42, True, True)

    @respx.mock
    async def test_hostnames_match_case_insensitively(self, cf_settings: Any) -> None:
        respx.post(GRAPHQL_URL).mock(side_effect=fake_cloudflare({13: [group("ParkAhead.EU", 3, 2)]}))
        result = await collect_cloudflare(7, end=END)
        assert _rows(result)["parkahead"] == (2, 3, 0, False, False)


class TestSiteLabel:
    @pytest.mark.parametrize(
        ("host", "label"),
        [(BLOG, "python-blog"), (PARK, "parkahead"), ("www.example.org", "example"), ("localhost", "localhost")],
    )
    def test_the_first_label(self, host: str, label: str) -> None:
        assert site_label(host, [host]) == label

    def test_two_hosts_with_one_label_keep_their_full_names(self) -> None:
        hosts = ["blog.example.org", "blog.example.net", PARK]
        assert [site_label(h, hosts) for h in hosts] == ["blog.example.org", "blog.example.net", "parkahead"]

    def test_a_name_given_in_the_setting_wins(self) -> None:
        """``blog=johnmathews.is``: the apex's first label would read "johnmathews" (John, 2026-12-08)."""
        from src.config import host_names

        names = host_names("blog=johnmathews.is, parkahead.eu")
        assert site_label("johnmathews.is", ["johnmathews.is", PARK], names) == "blog"
        assert site_label(PARK, ["johnmathews.is", PARK], names) == "parkahead"


# ---------------------------------------------------------------------------
# Not configured, and failures: never raise, say so
# ---------------------------------------------------------------------------


class TestNotConfigured:
    @pytest.mark.parametrize(
        "missing", ["cloudflare_analytics_token", "cloudflare_account_id", "report_cloudflare_hosts"]
    )
    @respx.mock
    async def test_any_setting_empty_sends_nothing(self, cf_settings: Any, missing: str) -> None:
        setattr(cf_settings, missing, "")
        route = respx.post(GRAPHQL_URL).mock(side_effect=fake_cloudflare(DAYS))
        result = await collect_cloudflare(7, end=END)
        assert result == CloudflareTraffic(state="not_configured")
        assert route.call_count == 0


class TestFailures:
    @pytest.mark.parametrize(
        "outcome",
        [
            httpx.Response(500, text="internal error"),
            httpx.Response(200, json={"data": None, "errors": [{"message": "not authorized for that account"}]}),
            httpx.Response(200, json={"data": {"viewer": {"accounts": []}}, "errors": None}),
            httpx.Response(200, json={"data": {"viewer": {"accounts": [{}]}}, "errors": None}),
            httpx.Response(200, text="<html>bad gateway</html>"),
            httpx.ReadTimeout("timed out"),
            httpx.ConnectError("refused"),
        ],
        ids=["http-500", "graphql-errors", "no-account", "no-groups", "not-json", "timeout", "connect"],
    )
    @respx.mock
    async def test_a_failed_day_fails_the_whole_and_stops(
        self, cf_settings: Any, outcome: httpx.Response | Exception
    ) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 3:
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome
            return fake_cloudflare(DAYS)(request)

        respx.post(GRAPHQL_URL).mock(side_effect=handler)
        result = await collect_cloudflare(7, end=END)
        assert result == CloudflareTraffic(state="failed")
        assert calls == 3  # no point asking for the other days: a partial week would be a wrong sum

    @respx.mock
    async def test_a_bad_number_fails(self, cf_settings: Any) -> None:
        bad = {
            13: [
                {
                    "count": "many",
                    "sum": {"visits": 1},
                    "avg": {"sampleInterval": 1},
                    "dimensions": {"requestHost": BLOG},
                }
            ]
        }
        respx.post(GRAPHQL_URL).mock(side_effect=fake_cloudflare(bad))
        assert (await collect_cloudflare(7, end=END)).state == "failed"


class TestTheTokenIsNeverLogged:
    @pytest.mark.parametrize("status", [200, 400, 500])
    @respx.mock
    async def test_not_in_any_log_line(self, cf_settings: Any, caplog: pytest.LogCaptureFixture, status: int) -> None:
        caplog.set_level(logging.DEBUG)
        body = {"data": None, "errors": [{"message": "bad"}]} if status == 200 else {"errors": [{"message": "x"}]}
        respx.post(GRAPHQL_URL).mock(return_value=httpx.Response(status, json=body))
        result = await collect_cloudflare(7, end=END)
        assert result.state == "failed"
        assert "Cloudflare" in caplog.text
        assert TOKEN not in caplog.text
        assert TOKEN[-8:] not in caplog.text

    @respx.mock
    async def test_not_in_the_success_path_either(self, cf_settings: Any, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.DEBUG)
        respx.post(GRAPHQL_URL).mock(side_effect=fake_cloudflare(DAYS))
        _ = await collect_cloudflare(7, end=END)
        assert TOKEN not in caplog.text


# ---------------------------------------------------------------------------
# Merging with the Traefik rows
# ---------------------------------------------------------------------------


def _traefik() -> TrafficData:
    return TrafficData(
        sites=[
            TrafficSite(site="apps", visitors=12, page_loads=20, visitors_last_week=8, source="traefik"),
            TrafficSite(site="journal", visitors=30, page_loads=55, visitors_last_week=20, source="traefik"),
        ],
        total_visitors=36,
        total_visitors_last_week=25,
        referrers=[],
        home_configured=True,
        home_visitors=0,
        countries=[CountryCount("Netherlands", 36)],
    )


def _cf_sites(estimated: bool = False, last_estimated: bool = True) -> tuple[TrafficSite, ...]:
    return (
        TrafficSite(
            site="python-blog",
            visitors=18,
            page_loads=18,
            visitors_last_week=42,
            source="cloudflare",
            estimated=estimated,
            last_week_estimated=last_estimated,
        ),
        TrafficSite(site="parkahead", visitors=0, page_loads=0, visitors_last_week=0, source="cloudflare"),
    )


class TestMerge:
    def test_cloudflare_rows_join_the_traefik_rows(self) -> None:
        merged = merge_traffic(_traefik(), CloudflareTraffic(state="ok", sites=_cf_sites()))
        assert merged is not None
        assert [s.site for s in merged.sites] == ["apps", "journal", "python-blog", "parkahead"]
        assert (merged.total_visitors, merged.total_visitors_last_week) == (36, 25)  # Traefik's, unchanged
        assert (merged.cloudflare, merged.traefik_ok) == ("ok", True)

    @pytest.mark.parametrize("state", ["not_configured", "failed"])
    def test_without_cloudflare_the_traefik_data_stands(self, state: Any) -> None:
        merged = merge_traffic(_traefik(), CloudflareTraffic(state=state))
        assert merged is not None
        assert merged.sites == _traefik().sites
        assert merged.cloudflare == state

    def test_cloudflare_alone_when_loki_failed(self) -> None:
        merged = merge_traffic(None, CloudflareTraffic(state="ok", sites=_cf_sites()))
        assert merged is not None
        assert [s.site for s in merged.sites] == ["python-blog", "parkahead"]
        assert merged.traefik_ok is False

    @pytest.mark.parametrize("state", ["not_configured", "failed"])
    def test_nothing_at_all(self, state: Any) -> None:
        assert merge_traffic(None, CloudflareTraffic(state=state)) is None


# ---------------------------------------------------------------------------
# The email
# ---------------------------------------------------------------------------


def _view(traffic: TrafficData | None) -> Any:
    from tests.test_report import empty_data

    return build_view(empty_data(), timezone="UTC", cost_warn_usd=50.0, traffic=traffic)


SPLIT_NOTE = 'Counted from the Traefik log; "home" is your home connection.'
CF_NOTE = (
    "CF: counted by Cloudflare Web Analytics, in visits, not visitors. It misses ad blockers and never counts the "
    "household (AdGuard blocks its beacon)."
)


class TestRendered:
    def test_rows_changes_and_the_cf_mark(self) -> None:
        view = _view(merge_traffic(_traefik(), CloudflareTraffic(state="ok", sites=_cf_sites())))
        assert view.traffic is not None
        assert [(r.site, r.visitors, r.change, r.cloudflare) for r in view.traffic.rows] == [
            ("journal", "30", "+50%", False),
            ("apps", "12", "+4", False),
            ("python-blog", "18", "about −57%", True),
            ("parkahead", "0", "±0", True),
        ]
        assert view.traffic.cloudflare_line is None
        assert view.traffic.note == f"{SPLIT_NOTE} {CF_NOTE}"
        # Cloudflare's rows are outside visits only (AdGuard blocks the beacon at home), and its note says so.
        assert "never counts the household" in CF_NOTE

    def test_the_board_stays_traefiks(self) -> None:
        view = _view(merge_traffic(_traefik(), CloudflareTraffic(state="ok", sites=_cf_sites())))
        board = next(r for r in view.board if r.label == "Site traffic")
        assert " · ".join(p.text for p in board.parts) == "36 visitors · up 44% · busiest: journal"

    def test_estimated_this_week_reads_about(self) -> None:
        view = _view(merge_traffic(_traefik(), CloudflareTraffic(state="ok", sites=_cf_sites(True, False))))
        assert view.traffic is not None
        blog = next(r for r in view.traffic.rows if r.site == "python-blog")
        # The change is worked out from a sampled figure, so it is an estimate too.
        assert (blog.visitors, blog.page_loads, blog.change) == ("about 18", "about 18", "about −57%")

    def test_plain_text(self) -> None:
        text = render_text(_view(merge_traffic(_traefik(), CloudflareTraffic(state="ok", sites=_cf_sites()))))
        assert "- journal: 30 visitors, 55 pages (+50%)\n" in text
        assert "- python-blog (CF): 18 visits, 18 pages (about −57%)\n" in text
        assert "- parkahead (CF): 0 visits, 0 pages (±0)\n" in text
        assert CF_NOTE in text
        assert "visitors, 18 pages" not in text

    def test_html(self) -> None:
        page = render_html(_view(merge_traffic(_traefik(), CloudflareTraffic(state="ok", sites=_cf_sites()))))
        table = page[page.rindex("Site traffic") :]
        assert ">python-blog <span" in table
        assert ">CF</span>" in table
        assert html.escape(CF_NOTE) in table
        assert 'white-space:nowrap;padding-left:10px;color:#475467;">about −57%</td>' in table

    def test_not_configured_line(self) -> None:
        view = _view(merge_traffic(_traefik(), CloudflareTraffic(state="not_configured")))
        assert view.traffic is not None
        assert [r.site for r in view.traffic.rows] == ["journal", "apps"]
        assert view.traffic.note == SPLIT_NOTE
        line = "Cloudflare Web Analytics not configured."
        assert view.traffic.cloudflare_line == line
        assert f"{SPLIT_NOTE}\n{line}\n" in render_text(view)
        assert line in render_html(view)

    def test_failed_line(self) -> None:
        view = _view(merge_traffic(_traefik(), CloudflareTraffic(state="failed")))
        assert view.traffic is not None
        assert [r.site for r in view.traffic.rows] == ["journal", "apps"]
        line = "Cloudflare Web Analytics could not be read; its sites are left out this week."
        assert view.traffic.cloudflare_line == line
        assert line in render_text(view)
        assert line in render_html(view)

    def test_cloudflare_alone(self) -> None:
        view = _view(merge_traffic(None, CloudflareTraffic(state="ok", sites=_cf_sites())))
        board = next(r for r in view.board if r.label == "Site traffic")
        assert [p.text for p in board.parts] == ["no data"]
        assert view.traffic is not None
        assert view.traffic.note == f"No Traefik numbers: Loki did not answer or is not configured. {CF_NOTE}"
        text = render_text(view)
        assert "## Site traffic\n\n- python-blog (CF): 18 visits" in text
        assert ">Site traffic</div>" in render_html(view)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


class TestSettings:
    def _settings(self, **overrides: Any) -> Any:
        from src.config import Settings

        base: dict[str, Any] = {
            "prometheus_url": "http://prometheus.test:9090",
            "grafana_url": "http://grafana.test:3000",
            "grafana_service_account_token": "glsa_test_fake",
            "llm_provider": "openai",
            "openai_api_key": "sk-test-fake",
        }
        return Settings(**{**base, **overrides})

    def test_defaults_are_off(self) -> None:
        settings = self._settings()
        assert (settings.cloudflare_analytics_token, settings.cloudflare_account_id) == ("", "")
        assert settings.report_cloudflare_hosts == ""

    def test_hosts_parse(self) -> None:
        from src.config import parse_hosts

        assert parse_hosts(f" {BLOG} ,, ParkAhead.EU ,") == [BLOG, PARK]
        assert parse_hosts("") == []

    def test_a_host_may_carry_a_name(self) -> None:
        from src.config import host_names, parse_hosts

        raw = " Blog = JohnMathews.is , parkahead.eu"
        assert parse_hosts(raw) == ["johnmathews.is", PARK]
        assert host_names(raw) == {"johnmathews.is": "blog"}
        assert self._settings(report_cloudflare_hosts=raw).report_cloudflare_hosts == raw

    @pytest.mark.parametrize(
        "value",
        ["blog=a.example.org,blog=b.example.org", "parkahead.eu,parkahead.eu", "parkahead=x.example.org,parkahead.eu"],
    )
    def test_two_items_with_one_row_name_are_refused(self, value: str) -> None:
        """Two hosts under one name would add into one row in the email and one stream in Loki."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError, match="REPORT_CLOUDFLARE_HOSTS"):
            self._settings(report_cloudflare_hosts=value)

    @pytest.mark.parametrize("value", ["=parkahead.eu", "my blog=johnmathews.is", "a=b=johnmathews.is"])
    def test_a_bad_name_is_refused(self, value: str) -> None:
        from pydantic import ValidationError

        with pytest.raises(ValidationError, match="REPORT_CLOUDFLARE_HOSTS"):
            self._settings(report_cloudflare_hosts=value)

    @pytest.mark.parametrize("value", ["https://parkahead.eu", "parkahead.eu/x", "park ahead.eu", "a.eu:443"])
    def test_a_url_or_junk_is_refused(self, value: str) -> None:
        from pydantic import ValidationError

        with pytest.raises(ValidationError, match="REPORT_CLOUDFLARE_HOSTS"):
            self._settings(report_cloudflare_hosts=value)


# ---------------------------------------------------------------------------
# generate_report with Cloudflare
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestGenerateReportWithCloudflare:
    @respx.mock
    async def test_the_email_has_both_sources(self, cf_settings: Any) -> None:
        from src.report.generator import _archivable, generate_report
        from tests.test_report_traffic import HITS, HOME_REGEX, LOKI, fake_loki

        cf_settings.report_traffic_home_ips = HOME_REGEX
        respx.get("http://grafana.test:3000/api/v1/provisioning/alert-rules").mock(return_value=httpx.Response(503))
        respx.get("http://prometheus.test:9090/api/v1/query").mock(return_value=httpx.Response(503))
        respx.get("https://pbs.test:8007/api2/json/status/datastore-usage").mock(return_value=httpx.Response(503))
        empty = {"status": "success", "data": {"resultType": "vector", "result": []}}

        def loki(request: httpx.Request) -> httpx.Response:
            if 'analytics="page"' in request.url.params["query"]:
                return fake_loki(HITS)(request)
            return httpx.Response(200, json=empty)

        respx.get(LOKI).mock(side_effect=loki)
        cf = respx.post(GRAPHQL_URL).mock(side_effect=fake_cloudflare({}))
        response = MagicMock()
        response.content = "[]"
        llm = MagicMock()
        llm.ainvoke = AsyncMock(return_value=response)
        with (
            patch("src.agent.llm.ChatOpenAI", return_value=llm),
            patch("src.report.generator._archive_report") as archive,
        ):
            result = await generate_report(7)

        assert cf.call_count == 14
        assert "- journal: 4 visitors (1 from home), 10 pages (+2)" in result.markdown
        assert "- python-blog (CF): 0 visits, 0 pages (±0)" in result.markdown
        assert "- parkahead (CF): 0 visits, 0 pages (±0)" in result.markdown
        assert "[--] Site traffic: 5 visitors (2 home) · up 67% · busiest: journal" in result.markdown
        assert ">CF</span>" in result.html
        data, _ = archive.call_args.args
        written = json.loads(json.dumps(dict(data), default=_archivable))
        assert written["traffic"]["cloudflare"] == "ok"
        assert [s["source"] for s in written["traffic"]["sites"]][-2:] == ["cloudflare", "cloudflare"]

    @respx.mock
    async def test_cloudflare_raising_leaves_the_traefik_rows(self, cf_settings: Any) -> None:
        from src.report.generator import _collect_site_traffic

        traefik = _traefik()
        with (
            patch("src.report.generator.collect_traffic", AsyncMock(return_value=traefik)),
            patch("src.report.generator.collect_cloudflare", AsyncMock(side_effect=RuntimeError("boom"))),
        ):
            merged = await _collect_site_traffic(7)
        assert merged is not None
        assert merged.sites == traefik.sites
        assert merged.cloudflare == "failed"


class TestNamedHostRow:
    @respx.mock
    async def test_the_row_takes_the_name_from_the_setting(self, cf_settings: Any) -> None:
        cf_settings.report_cloudflare_hosts = f"blog=johnmathews.is,{PARK}"
        respx.post(GRAPHQL_URL).mock(side_effect=fake_cloudflare({13: [group("johnmathews.is", 4, 3)]}))
        result = await collect_cloudflare(7, end=END)
        assert [s.site for s in result.sites] == ["blog", "parkahead"]
        assert _rows(result)["blog"][:2] == (3, 4)
