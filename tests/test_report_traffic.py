"""Site traffic for the weekly email (``src/report/traffic.py``): the queries, a fake Loki and the maths.

The fake Loki does not hand back canned numbers: it evaluates the query it receives over a list of Traefik access
lines, with the regexp and the user-agent filter taken from that query's text. So a test that says "the home IP is
counted and split out" proves it through the queries the collector really sends.

Countries come from the real offline lookup (``src/report/countries.py``), so the visitors that need one use public
addresses whose registry country is stable (RIPE NCC's own server is in the Netherlands, IONOS's in Germany); every
other address is a documentation one (RFC 5737 / RFC 3849), which has no country.
"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import respx

from src.report import traffic as traffic_mod
from src.report.render import (
    CountryCount,
    Referrer,
    TrafficData,
    TrafficSite,
    build_view,
    render_html,
    render_text,
)
from src.report.traffic import (
    APPS_PAGE_LABEL,
    MAX_IP_SERIES,
    PAGE_LOAD_PIPELINE,
    QUERY_TIMEOUT_SECONDS,
    STREAM_SELECTOR,
    TOP_REFERRERS,
    collect_traffic,
    label_referrers,
    page_loads_by_site_query,
    referrers_query,
    split_home,
    total_visitors_query,
    visitors_by_ip_query,
    visitors_by_site_query,
)

LOKI = "http://loki.test:3100/loki/api/v1/query"
# Documentation addresses (RFC 5737 / RFC 3849), never a real one: the repo is public. The home setting is a regex
# list (alternatives): the home IPv4 address and an IPv6 prefix.
HOME = "198.51.100.7"
HOME_V6 = "2001:db8:feed::2"
HOME_REGEX = r"198\.51\.100\.7|2001:db8:feed:.*"
# Public addresses with a stable registry country (see the module docstring).
NL = "193.0.6.139"
DE = "217.160.0.1"
SAFARI = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 Version/27.2 Mobile Safari/604.1"
END = datetime(2026, 12, 15, 19, 0, tzinfo=UTC)

# ---------------------------------------------------------------------------
# The pin: the Site visitors dashboard's expressions, copied from home-server's
# roles/infra_vm/files/grafana/dashboards/site-visitors.json (2026-12-07 export). That repo is private and not in CI,
# so the strings live here. If the dashboard changes, copy the new strings and change PAGE_LOAD_PIPELINE with them.
# ---------------------------------------------------------------------------

DASHBOARD_BY_SITE_VISITORS = r"""count by (site) (sum by (site, ip) (count_over_time({service_name="traefik", analytics="page"} | regexp `^(?P<ip>[^ ,]+)\S* - \S+ \[[^\]]+\] "(?P<method>[A-Z]+) (?P<path>[^ "]+)[^"]*" (?P<status>\d+) \S+ "(?:https?://(?P<ref_host>[^/"]+)[^"]*|[^"]*)" "(?P<ua>[^"]*)" \d+ "(?P<site>[a-z]+)(?:-[a-z]+)?@file"` | ua!~"(?i)(^-?$|bot|crawl|spider|slurp|curl|wget|python|go-http|httpx|axios|node-fetch|undici|okhttp|java/|libwww|scrapy|headless|lighthouse|monitor|uptime|blackbox|gatus|prometheus|grafana|preview|facebookexternalhit|whatsapp|telegram|slack|discord|embedly|claude|anthropic|openai|chatgpt|gptbot|zgrab|masscan|nuclei|censys|expanse|site-analytics-check)" | ip!~`^(?:$exclude_ip)$` [$__range])))"""  # noqa: E501
DASHBOARD_BY_SITE_PAGE_LOADS = r"""sum by (site) (count_over_time({service_name="traefik", analytics="page"} | regexp `^(?P<ip>[^ ,]+)\S* - \S+ \[[^\]]+\] "(?P<method>[A-Z]+) (?P<path>[^ "]+)[^"]*" (?P<status>\d+) \S+ "(?:https?://(?P<ref_host>[^/"]+)[^"]*|[^"]*)" "(?P<ua>[^"]*)" \d+ "(?P<site>[a-z]+)(?:-[a-z]+)?@file"` | ua!~"(?i)(^-?$|bot|crawl|spider|slurp|curl|wget|python|go-http|httpx|axios|node-fetch|undici|okhttp|java/|libwww|scrapy|headless|lighthouse|monitor|uptime|blackbox|gatus|prometheus|grafana|preview|facebookexternalhit|whatsapp|telegram|slack|discord|embedly|claude|anthropic|openai|chatgpt|gptbot|zgrab|masscan|nuclei|censys|expanse|site-analytics-check)" | ip!~`^(?:$exclude_ip)$` [$__range]))"""  # noqa: E501
DASHBOARD_VISITORS = r"""count(sum by (ip) (count_over_time({service_name="traefik", analytics="page"} | regexp `^(?P<ip>[^ ,]+)\S* - \S+ \[[^\]]+\] "(?P<method>[A-Z]+) (?P<path>[^ "]+)[^"]*" (?P<status>\d+) \S+ "(?:https?://(?P<ref_host>[^/"]+)[^"]*|[^"]*)" "(?P<ua>[^"]*)" \d+ "(?P<site>[a-z]+)(?:-[a-z]+)?@file"` | ua!~"(?i)(^-?$|bot|crawl|spider|slurp|curl|wget|python|go-http|httpx|axios|node-fetch|undici|okhttp|java/|libwww|scrapy|headless|lighthouse|monitor|uptime|blackbox|gatus|prometheus|grafana|preview|facebookexternalhit|whatsapp|telegram|slack|discord|embedly|claude|anthropic|openai|chatgpt|gptbot|zgrab|masscan|nuclei|censys|expanse|site-analytics-check)" | ip!~`^(?:$exclude_ip)$` [$__range])))"""  # noqa: E501


def _as_dashboard_reads_it(expr: str, days: int = 7) -> str:
    """The dashboard's expression with its "Leave out IPs" box empty, ``$__range`` = the time range.

    The email counts the home connection and splits it out, so it leaves no IP out. An empty box makes the dashboard
    send ``| ip!~`^(?:)$` ``, which drops only an empty address, and the line regexp never yields one: the same
    counts as no filter at all, which is what the email sends.
    """
    return expr.replace(" | ip!~`^(?:$exclude_ip)$`", "").replace("$__range", f"{days}d")


class TestPinnedToTheDashboard:
    def test_visitors_by_site_equals_the_dashboard(self) -> None:
        assert visitors_by_site_query(7) == _as_dashboard_reads_it(DASHBOARD_BY_SITE_VISITORS)

    def test_page_loads_by_site_equals_the_dashboard(self) -> None:
        assert page_loads_by_site_query(7) == _as_dashboard_reads_it(DASHBOARD_BY_SITE_PAGE_LOADS)

    def test_total_visitors_equals_the_dashboard(self) -> None:
        assert total_visitors_query(7) == _as_dashboard_reads_it(DASHBOARD_VISITORS)

    def test_visitors_by_ip_is_the_inner_sum_of_the_visitors_query(self) -> None:
        """The per-IP query is the dashboard visitors query without its outer count: the same lines, one series per
        (site, IP), so it adds no scan Loki does not already do for the visitors per site."""
        expected = f"sum by (site, ip) (count_over_time({STREAM_SELECTOR} {PAGE_LOAD_PIPELINE} [7d]))"
        assert visitors_by_ip_query(7) == expected
        assert visitors_by_site_query(7) == f"count by (site) ({expected})"

    def test_the_pipeline_constant_is_the_dashboards(self) -> None:
        assert STREAM_SELECTOR + " " + PAGE_LOAD_PIPELINE in DASHBOARD_VISITORS


# ---------------------------------------------------------------------------
# Query strings
# ---------------------------------------------------------------------------


def _all_queries(days: int = 7) -> list[str]:
    return [
        visitors_by_site_query(days),
        page_loads_by_site_query(days),
        total_visitors_query(days),
        referrers_query(days),
        visitors_by_ip_query(days),
        visitors_by_site_query(days, offset_days=days),
        total_visitors_query(days, offset_days=days),
    ]


class TestQueryStrings:
    def test_every_query_reads_only_the_labelled_page_stream(self) -> None:
        for query in _all_queries():
            selectors = re.findall(r"\{[^}]*\}", re.sub(r"`[^`]*`", "", query))
            assert selectors == ['{service_name="traefik", analytics="page"}'], query[:60]

    def test_no_query_leaves_an_ip_out(self) -> None:
        """Home is counted and split out in Python (REPORT_TRAFFIC_HOME_IPS), never dropped in Loki."""
        for query in _all_queries():
            assert "ip!~" not in query, query[:60]
            assert "ip=~" not in query, query[:60]

    def test_the_range_and_the_offset(self) -> None:
        assert visitors_by_site_query(7).endswith(" [7d])))")
        assert visitors_by_site_query(7, offset_days=7).endswith(" [7d] offset 7d)))")
        assert total_visitors_query(14, offset_days=14).endswith(" [14d] offset 14d)))")
        assert visitors_by_ip_query(14).endswith(" [14d]))")

    def test_referrers_count_visitors_and_skip_an_empty_referer(self) -> None:
        query = referrers_query(7)
        assert query.startswith("count by (ref_host) (sum by (ref_host, ip) (count_over_time(")
        assert query.endswith(' | ref_host!="" [7d])))')


# ---------------------------------------------------------------------------
# A fake Loki that evaluates the queries over Traefik access lines
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Hit:
    """One page load: ``week`` 0 = the report's week, 1 = the week before."""

    ip: str
    site: str
    referer: str = "-"
    ua: str = SAFARI
    week: int = 0

    def line(self) -> str:
        return (
            f'{self.ip} - - [10/Dec/2026:22:45:27 +0000] "GET /page HTTP/1.1" 200 0 "{self.referer}" "{self.ua}" '
            f'847 "{self.site}@file" "http://backend:8083" 0ms'
        )


HITS = [
    *[Hit(NL, "journal", "https://duckduckgo.com/?q=x")] * 3,
    Hit(NL, "tracker", "https://apps.example.org/"),
    Hit(DE, "journal"),
    *[Hit("2001:db8::5", "apps", "https://duckduckgo.com/")] * 2,
    Hit("2001:db8::5", "journal", "https://journal.example.org/week/1"),
    # The home connection, on two addresses: counted, and split out by the setting. `sre` is visited only from home.
    *[Hit(HOME, "journal", "https://apps.example.org/")] * 5,
    *[Hit(HOME, "sre")] * 2,
    Hit(HOME_V6, "apps"),
    # Bots and monitors, dropped by the user-agent filter.
    *[Hit("203.0.113.50", "tracker", ua="Mozilla/5.0 (compatible; Googlebot/2.1)")] * 4,
    Hit("203.0.113.12", "apps", ua="curl/8.7.1"),
    Hit("203.0.113.13", "apps", ua="-"),
    # The week before.
    *[Hit("203.0.113.20", "journal", week=1)] * 2,
    Hit("203.0.113.21", "journal", week=1),
    *[Hit("203.0.113.21", "timer", week=1)] * 3,
    Hit(HOME, "timer", week=1),
]


def _evaluate(query: str, hits: list[Hit]) -> list[dict[str, object]]:
    """Evaluate one of the collector's query shapes the way Loki would, from the query's own text."""
    line_re = re.compile(re.search(r"\| regexp `([^`]*)`", query).group(1))  # type: ignore[union-attr]
    ua_re = re.compile(re.search(r'\| ua!~"((?:[^"\\]|\\.)*)"', query).group(1))  # type: ignore[union-attr]
    week = 1 if " offset " in query else 0
    rows: list[dict[str, str]] = []
    for hit in hits:
        if hit.week != week:
            continue
        found = line_re.search(hit.line())
        assert found, hit
        labels = {k: v or "" for k, v in found.groupdict().items()}
        if ua_re.search(labels["ua"]):
            continue
        if '| ref_host!=""' in query and not labels["ref_host"]:
            continue
        rows.append(labels)

    def vector(counts: dict[tuple[tuple[str, str], ...], int]) -> list[dict[str, object]]:
        return [{"metric": dict(key), "value": [END.timestamp(), str(n)]} for key, n in counts.items()]

    def distinct(by: str | None) -> dict[tuple[tuple[str, str], ...], int]:
        seen: dict[tuple[tuple[str, str], ...], set[str]] = {}
        for r in rows:
            key = ((by, r[by]),) if by else ()
            seen.setdefault(key, set()).add(r["ip"])
        return {k: len(v) for k, v in seen.items()}

    if query.startswith("count by (site)"):
        return vector(distinct("site"))
    if query.startswith("count by (ref_host)"):
        return vector(distinct("ref_host"))
    if query.startswith("count(sum by (ip)"):
        return vector(distinct(None)) if rows else []
    if query.startswith("sum by (site, ip)"):
        per_ip: dict[tuple[tuple[str, str], ...], int] = {}
        for r in rows:
            key = (("site", r["site"]), ("ip", r["ip"]))
            per_ip[key] = per_ip.get(key, 0) + 1
        return vector(per_ip)
    if query.startswith("sum by (site)"):
        loads: dict[tuple[tuple[str, str], ...], int] = {}
        for r in rows:
            loads[(("site", r["site"]),)] = loads.get((("site", r["site"]),), 0) + 1
        return vector(loads)
    raise AssertionError(f"unexpected query shape: {query[:60]}")


def fake_loki(
    hits: list[Hit], fail: Callable[[str], httpx.Response | Exception | None] | None = None
) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        query = request.url.params["query"]
        if fail is not None:
            outcome = fail(query)
            if isinstance(outcome, Exception):
                raise outcome
            if outcome is not None:
                return outcome
        result = _evaluate(query, hits)
        return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": result}})

    return handler


@pytest.fixture
def traffic_settings(mock_settings: Any) -> Any:
    mock_settings.report_traffic_home_ips = HOME_REGEX
    mock_settings.report_traffic_apps_page_host = "apps.example.org"
    return mock_settings


def _by_site(data: TrafficData) -> dict[str, tuple[int, int, int | None, int | None]]:
    """site: (visitors, page loads, last week's visitors, visitors from home)."""
    return {s.site: (s.visitors, s.page_loads, s.visitors_last_week, s.home_visitors) for s in data.sites}


class TestCollectTraffic:
    @respx.mock
    async def test_counts_from_the_fake_loki(self, traffic_settings: Any) -> None:
        respx.get(LOKI).mock(side_effect=fake_loki(HITS))
        data = await collect_traffic(7, end=END)
        assert data is not None
        assert _by_site(data) == {
            "journal": (4, 10, 2, 1),
            "apps": (2, 3, None, 1),
            "sre": (1, 2, None, 1),
            "tracker": (1, 1, None, 0),
            "timer": (0, 0, 2, 0),
        }
        assert [s.site for s in data.sites] == ["journal", "apps", "sre", "tracker", "timer"]
        assert all(s.source == "traefik" for s in data.sites)

    @respx.mock
    async def test_total_is_distinct_ips_across_sites_not_the_sum(self, traffic_settings: Any) -> None:
        respx.get(LOKI).mock(side_effect=fake_loki(HITS))
        data = await collect_traffic(7, end=END)
        assert data is not None
        assert sum(s.visitors for s in data.sites) == 8
        assert data.total_visitors == 5
        assert data.total_visitors_last_week == 3

    @respx.mock
    async def test_home_is_counted_and_split_out(self, traffic_settings: Any) -> None:
        """Both home addresses (the regex list's two alternatives) count, once each, in the total and as home."""
        route = respx.get(LOKI).mock(side_effect=fake_loki(HITS))
        data = await collect_traffic(7, end=END)
        assert data is not None
        assert route.call_count == 7
        assert data.home_configured is True
        assert data.home_visitors == 2
        assert _by_site(data)["sre"] == (1, 2, None, 1)  # visited only from home, still a site

    @respx.mock
    async def test_outside_visitors_by_country(self, traffic_settings: Any) -> None:
        """Distinct outside IPs across every site: NL visited two sites and counts once; a documentation address has
        no country."""
        respx.get(LOKI).mock(side_effect=fake_loki(HITS))
        data = await collect_traffic(7, end=END)
        assert data is not None
        assert list(data.countries or []) == [
            CountryCount("Germany", 1),
            CountryCount("Netherlands", 1),
            CountryCount("unknown", 1),
        ]

    @respx.mock
    async def test_an_empty_setting_tells_no_home_apart(self, traffic_settings: Any) -> None:
        traffic_settings.report_traffic_home_ips = ""
        respx.get(LOKI).mock(side_effect=fake_loki(HITS))
        data = await collect_traffic(7, end=END)
        assert data is not None
        assert _by_site(data)["journal"] == (4, 10, 2, None)
        assert all(s.home_visitors is None for s in data.sites)
        assert (data.home_configured, data.home_visitors) == (False, None)
        # Every visitor is in the countries, the home addresses (documentation ones here) as unknown.
        assert list(data.countries or []) == [
            CountryCount("Germany", 1),
            CountryCount("Netherlands", 1),
            CountryCount("unknown", 3),
        ]

    @respx.mock
    async def test_referrers_label_the_apps_page_and_drop_own_sites(self, traffic_settings: Any) -> None:
        respx.get(LOKI).mock(side_effect=fake_loki(HITS))
        data = await collect_traffic(7, end=END)
        assert data is not None
        assert list(data.referrers) == [Referrer(APPS_PAGE_LABEL, 2), Referrer("duckduckgo.com", 2)]

    @respx.mock
    async def test_referrers_as_they_are_without_an_apps_page_host(self, traffic_settings: Any) -> None:
        traffic_settings.report_traffic_apps_page_host = ""
        respx.get(LOKI).mock(side_effect=fake_loki(HITS))
        data = await collect_traffic(7, end=END)
        assert data is not None
        assert list(data.referrers) == [
            Referrer("apps.example.org", 2),
            Referrer("duckduckgo.com", 2),
            Referrer("journal.example.org", 1),
        ]

    @respx.mock
    async def test_instant_queries_at_the_reports_end_with_a_30s_timeout(self, traffic_settings: Any) -> None:
        route = respx.get(LOKI).mock(side_effect=fake_loki(HITS))
        _ = await collect_traffic(7, end=END)
        assert QUERY_TIMEOUT_SECONDS == 30.0
        for call in route.calls:
            assert call.request.url.params["time"] == str(int(END.timestamp() * 1e9))
            assert call.request.extensions["timeout"]["read"] == QUERY_TIMEOUT_SECONDS

    @respx.mock
    async def test_first_week_last_week_is_empty(self, traffic_settings: Any) -> None:
        respx.get(LOKI).mock(side_effect=fake_loki([h for h in HITS if h.week == 0]))
        data = await collect_traffic(7, end=END)
        assert data is not None
        assert data.total_visitors_last_week == 0
        assert all(s.visitors_last_week is None for s in data.sites)

    @respx.mock
    async def test_a_quiet_week(self, traffic_settings: Any) -> None:
        respx.get(LOKI).mock(side_effect=fake_loki([]))
        data = await collect_traffic(7, end=END)
        assert data == TrafficData(
            sites=[],
            total_visitors=0,
            total_visitors_last_week=0,
            referrers=[],
            home_configured=True,
            home_visitors=0,
            countries=[],
        )

    async def test_loki_not_configured(self, traffic_settings: Any) -> None:
        traffic_settings.loki_url = ""
        assert await collect_traffic(7, end=END) is None


class TestFailures:
    @pytest.mark.parametrize(
        "outcome",
        [
            httpx.Response(500, text="too many outstanding requests"),
            httpx.Response(200, json={"status": "error", "error": "query timed out"}),
            httpx.Response(200, json={"status": "success", "data": {"resultType": "streams", "result": []}}),
            httpx.ReadTimeout("timed out"),
            httpx.ConnectError("refused"),
        ],
    )
    @respx.mock
    async def test_this_week_failing_gives_none(
        self, traffic_settings: Any, outcome: httpx.Response | Exception
    ) -> None:
        respx.get(LOKI).mock(side_effect=fake_loki(HITS, fail=lambda q: None if " offset " in q else outcome))
        assert await collect_traffic(7, end=END) is None

    @respx.mock
    async def test_only_the_referrers_failing_gives_none(self, traffic_settings: Any) -> None:
        def fail(query: str) -> httpx.Response | None:
            return httpx.Response(503) if query.startswith("count by (ref_host)") else None

        respx.get(LOKI).mock(side_effect=fake_loki(HITS, fail=fail))
        assert await collect_traffic(7, end=END) is None

    @pytest.mark.parametrize(
        "outcome",
        [httpx.Response(500), httpx.ReadTimeout("timed out"), httpx.Response(200, json={"status": "error"})],
    )
    @respx.mock
    async def test_the_per_ip_query_failing_keeps_the_rows_without_home_or_countries(
        self, traffic_settings: Any, outcome: httpx.Response | Exception
    ) -> None:
        respx.get(LOKI).mock(
            side_effect=fake_loki(HITS, fail=lambda q: outcome if q.startswith("sum by (site, ip)") else None)
        )
        data = await collect_traffic(7, end=END)
        assert data is not None
        assert _by_site(data) == {
            "journal": (4, 10, 2, None),
            "apps": (2, 3, None, None),
            "sre": (1, 2, None, None),
            "tracker": (1, 1, None, None),
            "timer": (0, 0, 2, None),
        }
        assert (data.total_visitors, data.total_visitors_last_week) == (5, 3)
        assert (data.home_configured, data.home_visitors, data.countries) == (True, None, None)
        text = render_text(build_view(_empty(), timezone="UTC", cost_warn_usd=50.0, traffic=data))
        assert "- journal: 4 visitors, 10 pages (+2)\n" in text
        assert "Outside home" not in text
        assert "Home and countries could not be read this week." in text

    @respx.mock
    async def test_too_many_ips_is_left_out_like_a_failure(self, traffic_settings: Any) -> None:
        """The per-IP answer is bounded: beyond MAX_IP_SERIES series the split and countries are left out."""
        # 250 addresses on two sites, one of them on a third: MAX_IP_SERIES + 1 (site, IP) series.
        sites = ("one", "two", "three")
        assert MAX_IP_SERIES == 500
        many = [Hit(f"203.0.113.{n % 250}", sites[n // 250]) for n in range(MAX_IP_SERIES + 1)]
        respx.get(LOKI).mock(side_effect=fake_loki(many))
        data = await collect_traffic(7, end=END)
        assert data is not None
        assert data.total_visitors == 250
        assert (data.home_visitors, data.countries) == (None, None)

    @respx.mock
    async def test_last_week_failing_keeps_this_week_without_deltas(self, traffic_settings: Any) -> None:
        def fail(query: str) -> Exception | None:
            return httpx.ReadTimeout("timed out") if " offset " in query else None

        respx.get(LOKI).mock(side_effect=fake_loki(HITS, fail=fail))
        data = await collect_traffic(7, end=END)
        assert data is not None
        assert data.total_visitors == 5
        assert data.total_visitors_last_week is None
        assert _by_site(data) == {
            "journal": (4, 10, None, 1),
            "apps": (2, 3, None, 1),
            "sre": (1, 2, None, 1),
            "tracker": (1, 1, None, 0),
        }
        assert data.home_visitors == 2

    @respx.mock
    async def test_a_bad_value_gives_none(self, traffic_settings: Any) -> None:
        def fail(query: str) -> httpx.Response | None:
            if query.startswith("sum by (site)"):
                bad = [{"metric": {"site": "journal"}, "value": [1, "NaN"]}]
                return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": bad}})
            return None

        respx.get(LOKI).mock(side_effect=fake_loki(HITS, fail=fail))
        assert await collect_traffic(7, end=END) is None


class TestQueriesRunOneAtATime:
    async def test_never_two_in_flight(self, traffic_settings: Any) -> None:
        """Loki was OOM-killed by parallel pieces of a long query (site-analytics.md): the six queries go in turn."""
        in_flight = 0
        most = 0
        handler = fake_loki(HITS)

        async def get(url: str, *, params: dict[str, str], timeout: float) -> httpx.Response:
            nonlocal in_flight, most
            in_flight += 1
            most = max(most, in_flight)
            await __import__("asyncio").sleep(0)
            in_flight -= 1
            request = httpx.Request("GET", url, params=params)
            response = handler(request)
            response.request = request
            return response

        client = MagicMock()
        client.get = get
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        with patch.object(traffic_mod.httpx, "AsyncClient", return_value=client):
            data = await collect_traffic(7, end=END)
        assert data is not None
        assert most == 1


# ---------------------------------------------------------------------------
# Referrers: top N, labels
# ---------------------------------------------------------------------------


class TestLabelReferrers:
    def test_top_n_by_count_then_name(self) -> None:
        counts = {"a.test": 3, "b.test": 9, "c.test": 3, "d.test": 1, "e.test": 5, "": 40}
        assert TOP_REFERRERS == 4
        assert label_referrers(counts, apps_page_host="") == [
            Referrer("b.test", 9),
            Referrer("e.test", 5),
            Referrer("a.test", 3),
            Referrer("c.test", 3),
        ]

    def test_apps_page_and_own_sites(self) -> None:
        counts = {"apps.example.org": 4, "timer.example.org": 7, "example.org": 2, "notexample.org": 1}
        assert label_referrers(counts, apps_page_host="apps.example.org") == [
            Referrer(APPS_PAGE_LABEL, 4),
            Referrer("example.org", 2),
            Referrer("notexample.org", 1),
        ]


# ---------------------------------------------------------------------------
# Week-over-week as the email shows it
# ---------------------------------------------------------------------------


def _view_traffic(data: TrafficData) -> tuple[str, list[tuple[str, str]], str]:
    from tests.test_report import empty_data

    view = build_view(empty_data(), timezone="UTC", cost_warn_usd=50.0, traffic=data)
    assert view.traffic is not None
    board = next(r for r in view.board if r.label == "Site traffic")
    assert board.status == "none"
    return " · ".join(p.text for p in board.parts), [(r.site, r.change) for r in view.traffic.rows], view.traffic.note


def _site(name: str, visitors: int, last: int | None) -> TrafficSite:
    return TrafficSite(site=name, visitors=visitors, page_loads=visitors * 2, visitors_last_week=last, source="traefik")


class TestWeekOverWeek:
    def test_changes(self) -> None:
        data = TrafficData(
            sites=[_site("journal", 30, 20), _site("apps", 5, None), _site("timer", 0, 4), _site("sre", 3, 1)],
            total_visitors=34,
            total_visitors_last_week=24,
            referrers=[],
        )
        board, rows, _ = _view_traffic(data)
        assert board == "34 visitors · up 42% · busiest: journal"
        assert rows == [("journal", "+50%"), ("apps", "new"), ("sre", "+2"), ("timer", "−4")]

    def test_first_week(self) -> None:
        data = TrafficData(
            sites=[_site("journal", 3, None), _site("apps", 1, None)],
            total_visitors=4,
            total_visitors_last_week=0,
            referrers=[],
        )
        board, rows, _ = _view_traffic(data)
        assert board == "4 visitors · new · busiest: journal"
        assert rows == [("journal", "new"), ("apps", "new")]

    def test_no_comparison_when_last_week_failed(self) -> None:
        data = TrafficData(
            sites=[_site("journal", 3, None)], total_visitors=3, total_visitors_last_week=None, referrers=[]
        )
        board, rows, _ = _view_traffic(data)
        assert board == "3 visitors · busiest: journal"
        assert rows == [("journal", "")]
        text = render_text(build_view(_empty(), timezone="UTC", cost_warn_usd=50.0, traffic=data))
        assert "- journal: 3 visitors, 6 pages\n" in text

    def test_a_quiet_week_names_no_busiest_site(self) -> None:
        data = TrafficData(sites=[_site("timer", 0, 2)], total_visitors=0, total_visitors_last_week=2, referrers=[])
        board, rows, _ = _view_traffic(data)
        assert board == "0 visitors · down 100%"
        assert rows == [("timer", "−2")]

    def test_the_note_says_how_home_is_counted(self) -> None:
        base = dict(sites=[_site("journal", 3, 1)], total_visitors=3, total_visitors_last_week=1, referrers=[])
        split = TrafficData(**base, home_configured=True, home_visitors=1, countries=[])  # type: ignore[arg-type]
        assert _view_traffic(split)[2] == 'Counted from the Traefik log; "home" is your home connection.'
        unset = TrafficData(**base, countries=[])  # type: ignore[arg-type]
        assert _view_traffic(unset)[2] == (
            "Counted from the Traefik log. Your home connection is counted, not told apart "
            "(REPORT_TRAFFIC_HOME_IPS is empty)."
        )
        failed = TrafficData(**base, home_configured=True)  # type: ignore[arg-type]
        failed_note = "Counted from the Traefik log. Home and countries could not be read this week."
        assert _view_traffic(failed)[2] == failed_note
        failed_unset = TrafficData(**base)  # type: ignore[arg-type]
        assert _view_traffic(failed_unset)[2] == (
            "Counted from the Traefik log. Your home connection is counted, not told apart "
            "(REPORT_TRAFFIC_HOME_IPS is empty). Countries could not be read this week."
        )

    def test_no_data_line(self) -> None:
        view = build_view(_empty(), timezone="UTC", cost_warn_usd=50.0, traffic=None)
        board = next(r for r in view.board if r.label == "Site traffic")
        assert (board.status, [p.text for p in board.parts]) == ("none", ["no data"])
        line = "No data: Loki did not answer or is not configured."
        assert f"## Site traffic\n\n{line}" in render_text(view)
        assert line in render_html(view)


def _empty() -> Any:
    from tests.test_report import empty_data

    return empty_data()


# ---------------------------------------------------------------------------
# Home and outside: the split per site, the country line, the board row
# ---------------------------------------------------------------------------


def _view(data: TrafficData) -> Any:
    return build_view(_empty(), timezone="UTC", cost_warn_usd=50.0, traffic=data)


def _home_site(name: str, visitors: int, home: int | None, last: int | None = None) -> TrafficSite:
    return TrafficSite(
        site=name, visitors=visitors, page_loads=visitors * 3, visitors_last_week=last, source="traefik",
        home_visitors=home,
    )  # fmt: skip


def _split(countries: list[CountryCount] | None, **overrides: Any) -> TrafficData:
    fields: dict[str, Any] = {
        "sites": [_home_site("apps", 3, 2), _home_site("timer", 2, 0, last=2), _home_site("sre", 1, 1, last=1)],
        "total_visitors": 4,
        "total_visitors_last_week": 3,
        "referrers": [],
        "home_configured": True,
        "home_visitors": 2,
        "countries": countries,
    }
    return TrafficData(**{**fields, **overrides})


def _cc(*pairs: tuple[str, int]) -> list[CountryCount]:
    return [CountryCount(name, n) for name, n in pairs]


def _countries_line(data: TrafficData) -> str | None:
    view = _view(data)
    assert view.traffic is not None
    if view.traffic.countries is None:
        return None
    return f"{view.traffic.countries_label}: {view.traffic.countries}"


class TestHomeSplit:
    def test_rows_carry_the_home_count(self) -> None:
        view = _view(_split(_cc(("Netherlands", 2))))
        assert view.traffic is not None
        assert [(r.site, r.visitors, r.home, r.change) for r in view.traffic.rows] == [
            ("apps", "3", "2", "new"),
            ("timer", "2", "", "±0"),  # none from home: nothing to say
            ("sre", "1", "1", "±0"),
        ]

    def test_text_body(self) -> None:
        text = render_text(_view(_split(_cc(("Netherlands", 2)))))
        assert "- apps: 3 visitors (2 from home), 9 pages (new)\n" in text
        assert "- timer: 2 visitors, 6 pages (±0)\n" in text
        assert "- sre: 1 visitor (1 from home), 3 pages (±0)\n" in text
        assert "- Outside home: Netherlands 2\n" in text
        # The line sits under the table, before "Came from".
        assert text.index("- Outside home:") > text.index("- sre:")

    def test_no_setting_omits_home_entirely(self) -> None:
        sites = [_home_site("apps", 3, None), _home_site("sre", 1, None, last=1)]
        data = _split(_cc(("Netherlands", 3), ("unknown", 1)), sites=sites, home_configured=False, home_visitors=None)
        view = _view(data)
        text, page = render_text(view), render_html(view)
        assert "home)" not in text
        assert " home<" not in page
        assert "- By country: Netherlands 3, unknown 1\n" in text
        assert "Outside home" not in text
        board = next(r for r in view.board if r.label == "Site traffic")
        assert " · ".join(p.text for p in board.parts) == "4 visitors · up 33% · busiest: apps"

    def test_board_row(self) -> None:
        view = _view(_split(_cc(("Netherlands", 2))))
        board = next(r for r in view.board if r.label == "Site traffic")
        assert board.status == "none"
        assert " · ".join(p.text for p in board.parts) == "4 visitors (2 home) · up 33% · busiest: apps"

    def test_board_row_without_home_visitors(self) -> None:
        view = _view(_split([], home_visitors=0))
        board = next(r for r in view.board if r.label == "Site traffic")
        assert " · ".join(p.text for p in board.parts) == "4 visitors · up 33% · busiest: apps"

    def test_html_puts_home_on_a_muted_second_line(self) -> None:
        page = render_html(_view(_split(_cc(("Netherlands", 2)))))
        table = page[page.rindex("Site traffic") :]
        assert '>3<br><span style="font-size:11px;color:#475467;">2 home</span></td>' in table
        assert "<li><b>Outside home:</b> Netherlands 2</li>" in table

    def test_the_home_line_adds_no_fixed_width(self) -> None:
        """At 375 px: the home count is a second line inside the Visitors cell, so the columns keep W3's widths."""
        page = render_html(_view(_split(_cc(("Netherlands", 2)))))
        section = page[page.rindex(">Site traffic") :]
        widths = sorted(int(w) for w in re.findall(r"(?<![-\w])width:(\d+)px", section))
        assert widths == [46, 52, 56, 110]
        # "2 home" at 11 px is about 40 px wide: it fits the 56 px Visitors column without widening it.
        assert len("99 home") * 6 < 56


class TestCountryLine:
    def test_top_five_then_other_then_unknown(self) -> None:
        countries = _cc(
            ("Japan", 1), ("Netherlands", 3), ("unknown", 2), ("Germany", 2), ("France", 1),
            ("United States", 2), ("Belgium", 1), ("Britain (UK)", 1),
        )  # fmt: skip
        assert _countries_line(_split(countries)) == (
            "Outside home: Netherlands 3, Germany 2, United States 2, Belgium 1, Britain (UK) 1, 2 other, unknown 2"
        )

    def test_five_or_fewer_have_no_other(self) -> None:
        countries = _cc(("Netherlands", 3), ("Germany", 1), ("Spain", 1), ("Italy", 1), ("Norway", 1))
        expected = "Outside home: Netherlands 3, Germany 1, Italy 1, Norway 1, Spain 1"
        assert _countries_line(_split(countries)) == expected

    def test_unknown_alone(self) -> None:
        assert _countries_line(_split(_cc(("unknown", 1)))) == "Outside home: unknown 1"

    def test_everyone_at_home(self) -> None:
        assert _countries_line(_split([])) == "Outside home: none"

    def test_a_quiet_week_has_no_line(self) -> None:
        assert _countries_line(_split([], sites=[], total_visitors=0, home_visitors=0)) is None

    def test_no_line_when_the_per_ip_query_failed(self) -> None:
        view = _view(_split(None, home_visitors=None))
        text, page = render_text(view), render_html(view)
        assert "Outside home" not in text
        assert "Outside home" not in page
        assert "- apps: 3 visitors (2 from home)" in text  # the per-site counts the collector had are still shown


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


class TestSetting:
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

    def test_defaults_tell_no_home_apart_and_label_nothing(self) -> None:
        settings = self._settings()
        assert settings.report_traffic_home_ips == ""
        assert settings.report_traffic_apps_page_host == ""

    def test_a_regex_list_is_kept(self) -> None:
        assert self._settings(report_traffic_home_ips=HOME_REGEX).report_traffic_home_ips == HOME_REGEX

    def test_a_broken_regex_is_refused(self) -> None:
        from pydantic import ValidationError

        with pytest.raises(ValidationError, match="REPORT_TRAFFIC_HOME_IPS"):
            self._settings(report_traffic_home_ips="198.51.(100")

    def test_the_old_name_is_gone(self) -> None:
        """Renamed before it was ever deployed: no alias, so a stale .env line is simply ignored."""
        from src.config import Settings

        assert "report_traffic_exclude_ips" not in Settings.model_fields


# ---------------------------------------------------------------------------
# generate_report with traffic
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestGenerateReportWithTraffic:
    @respx.mock
    async def test_the_email_shows_the_traffic_and_the_archive_keeps_it(self, traffic_settings: Any) -> None:
        from src.report.generator import _archivable, generate_report

        respx.get("http://grafana.test:3000/api/v1/provisioning/alert-rules").mock(return_value=httpx.Response(503))
        respx.get("http://prometheus.test:9090/api/v1/query").mock(return_value=httpx.Response(503))
        respx.get("https://pbs.test:8007/api2/json/status/datastore-usage").mock(return_value=httpx.Response(503))

        empty = {"status": "success", "data": {"resultType": "vector", "result": []}}

        def loki(request: httpx.Request) -> httpx.Response:
            if 'analytics="page"' in request.url.params["query"]:
                return fake_loki(HITS)(request)
            return httpx.Response(200, json=empty)  # the log-error queries

        respx.get(LOKI).mock(side_effect=loki)
        response = MagicMock()
        response.content = "[]"
        llm = MagicMock()
        llm.ainvoke = AsyncMock(return_value=response)
        with (
            patch("src.agent.llm.ChatOpenAI", return_value=llm),
            patch("src.report.generator._archive_report") as archive,
        ):
            result = await generate_report(7)

        assert "[--] Site traffic: 5 visitors (2 home) · up 67% · busiest: journal" in result.markdown
        assert "## Site traffic (5 visitors, last week 3)" in result.markdown
        assert "- journal: 4 visitors (1 from home), 10 pages (+2)" in result.markdown
        assert "- tracker: 1 visitor, 1 page (new)" in result.markdown
        assert "- timer: 0 visitors, 0 pages (−2)" in result.markdown
        assert "- Outside home: Germany 1, Netherlands 1, unknown 1" in result.markdown
        assert "- Came from: apps page 2, duckduckgo.com 2" in result.markdown
        assert '"home" is your home connection.' in result.markdown
        assert "journal" in result.html
        data, _ = archive.call_args.args
        written = json.loads(json.dumps(dict(data), default=_archivable))  # what _archive_report stores
        assert written["traffic"]["total_visitors"] == 5
        assert written["traffic"]["home_visitors"] == 2
        assert written["traffic"]["sites"][0] == {
            "site": "journal",
            "visitors": 4,
            "page_loads": 10,
            "visitors_last_week": 2,
            "source": "traefik",
            "estimated": False,
            "last_week_estimated": False,
            "home_visitors": 1,
        }
        # The archive keeps every country, not just the email's top five.
        assert written["traffic"]["countries"] == [
            {"country": "Germany", "visitors": 1},
            {"country": "Netherlands", "visitors": 1},
            {"country": "unknown", "visitors": 1},
        ]
        assert written["traffic"]["cloudflare"] == "not_configured"
        assert "Cloudflare Web Analytics not configured." in result.markdown


class TestHomePatternWithFlags:
    """The pattern the startup check accepts is the one the report matches with: a leading flag must not crash it."""

    def test_a_leading_flag_matches_and_does_not_raise(self) -> None:
        per_site, total, _ = split_home([("apps", "2001:DB8::1"), ("apps", "203.0.113.9")], r"(?i)2001:db8::.*")
        assert (per_site, total) == ({"apps": 1}, 1)

    def test_still_anchored_to_the_whole_address(self) -> None:
        per_site, total, _ = split_home([("apps", "203.0.113.90")], r"203\.0\.113\.9|198\.51\.100\.1")
        assert (per_site, total) == ({}, 0)
