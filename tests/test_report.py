"""Unit tests for the report module: the view model, both renderers, the "needs you" list and the pure helpers.

Pure functions, no I/O, except the respx-mocked SLI query test and the scheduler's cron test.
"""

import html
import json
import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from src.memory.store import _extract_report_metrics
from src.report.email import is_email_configured
from src.report.generator import (
    AlertSummaryData,
    BackupGroupHealth,
    BackupHealthData,
    CostData,
    DatastoreHealth,
    LokiErrorSummary,
    ReportData,
    SLOStatusData,
    _aggregate_by_normalized_name,
    _collect_slo_status,
    _needs_you_input,
    _normalize_service_name,
    _scalar_value,
    parse_needs_you,
    rule_based_needs_you,
)
from src.report.render import (
    IMAGE_UPDATE_RULES,
    NeedsYouItem,
    Referrer,
    ReportView,
    TrafficData,
    TrafficSite,
    build_view,
    finite,
    render_html,
    render_text,
    split_alerts,
)

TZ = "Europe/Amsterdam"
# Tue 8 Dec 2026, 20:00 CET: the scheduled run.
GENERATED_AT = "2026-12-08T19:00:00+00:00"
NOW_TS = int(datetime.fromisoformat(GENERATED_AT).timestamp())

LLM_ITEMS = [
    {
        "title": "Library can't reach Claude: its login was rejected.",
        "action": "Log in again on the documents host (library `docs/llm-backends.md` §5.1).",
    },
    {
        "title": "Immich frame proxy can't reach Immich.",
        "action": "Check that immich-server answers on its port.",
    },
]


def _rest(current: bool) -> dict[str, int]:
    """The 20 small services of 2026-12-01: 172 errors this week, 1,544 the week before (none new)."""
    if current:
        return {f"svc-{i:02d}": 9 if i < 12 else 8 for i in range(20)}
    return {f"svc-{i:02d}": 78 if i < 4 else 77 for i in range(20)}


def fixture_20261201(needs_you: list[dict[str, str]] | None = None, source: str = "claude") -> ReportData:
    """The data behind the email of Tue 1 Dec 2026 (evaluation report F1/F2), dated a week later."""
    current = {
        "onecli": 1115,
        "alloy": 814,
        "immichframe-proxy": 761,
        "slskd": 384,
        "library-webserver": 182,
        "prowlarr": 160,
        "radarr": 143,
        "fitness": 122,
        "immich-server": 98,
        "sshd": 48,
        **_rest(current=True),
    }
    previous = {
        "onecli": 849,
        "alloy": 863,
        "slskd": 1527,
        "prowlarr": 68,
        "radarr": 41,
        "fitness": 35,
        "immich-server": 3440,
        "sshd": 104,
        **_rest(current=False),
    }
    backups = [
        BackupGroupHealth(
            backup_type="ct", backup_id=str(100 + i), last_backup_ts=NOW_TS - 3600, backup_count=9, stale=False
        )
        for i in range(14)
    ] + [
        BackupGroupHealth(
            backup_type="vm", backup_id=str(200 + i), last_backup_ts=NOW_TS - 7200, backup_count=9, stale=False
        )
        for i in range(4)
    ]
    return ReportData(
        generated_at=GENERATED_AT,
        lookback_days=7,
        alerts=AlertSummaryData(
            total_rules=37,
            active_alerts=14,
            alerts_by_severity={"unknown": 14},
            active_alert_names=["Container image stale"] * 11 + ["App update available"] * 3,
        ),
        slo_status=SLOStatusData(
            p95_latency_seconds=float("nan"),
            tool_success_rate=0.995,
            llm_error_rate=0.0,
            availability=0.9807,
            component_availability={
                "oauth_token": 0.8265,
                "loki": 0.99996,
                "prometheus": 1.0,
                "grafana": 0.99995,
                "mcp_server": 0.9999,
            },
        ),
        cost=CostData(by_app={"journal": 35.54, "library": 0.06, "sre-agent": 1.74}, estimated_cost_usd=37.34),
        loki_errors=LokiErrorSummary(
            errors_by_service=current,
            total_errors=sum(current.values()),
            previous_total_errors=sum(previous.values()),
            previous_errors_by_service=previous,
            error_samples={
                "library-webserver": "OAuth refresh token rejected (invalid_grant)",
                "immichframe-proxy": "connect() failed (111: Connection refused) while connecting to upstream",
                "onecli": "proxy: upstream timed out",
            },
        ),
        backup_health=BackupHealthData(
            datastores=[
                DatastoreHealth(store="backups", total_bytes=983 * 10**9, used_bytes=489 * 10**9, usage_percent=49.7)
            ],
            backups=backups,
            stale_count=0,
            total_count=18,
        ),
        needs_you=LLM_ITEMS if needs_you is None else needs_you,
        needs_you_source=source,
    )


def empty_data(**overrides: Any) -> ReportData:
    """Every collector failed; the LLM said nothing."""
    data = ReportData(
        generated_at=GENERATED_AT,
        lookback_days=7,
        alerts=None,
        slo_status=None,
        cost=None,
        loki_errors=None,
        backup_health=None,
        needs_you=[],
        needs_you_source="claude",
    )
    data.update(overrides)  # type: ignore[typeddict-item]
    return data


def view_of(data: ReportData, cost_warn_usd: float = 50.0, traffic: TrafficData | None = None) -> ReportView:
    return build_view(data, timezone=TZ, cost_warn_usd=cost_warn_usd, traffic=traffic)


def board(view: ReportView) -> dict[str, tuple[str, str]]:
    """Status board as {label: (status, text)}."""
    return {row.label: (row.status, " · ".join(p.text for p in row.parts)) for row in view.board}


def section(text: str, start: str, end: str) -> str:
    """The part of *text* between the first *start* and the next *end*."""
    i = text.index(start)
    return text[i : text.index(end, i + len(start))]


# ---------------------------------------------------------------------------
# NaN guard (F3)
# ---------------------------------------------------------------------------


class TestFinite:
    def test_nan_and_inf_become_none(self) -> None:
        assert finite(float("nan")) is None
        assert finite(float("inf")) is None
        assert finite(float("-inf")) is None

    def test_numbers_pass_and_other_values_are_none(self) -> None:
        assert finite(0.5) == 0.5
        assert finite(3) == 3.0
        assert finite(None) is None
        assert finite("0.5") is None
        assert finite(True) is None

    def test_prometheus_nan_scalar_is_none(self) -> None:
        assert _scalar_value([{"metric": {}, "value": [1, "NaN"]}]) is None
        assert _scalar_value([{"metric": {}, "value": [1, "+Inf"]}]) is None
        assert _scalar_value([{"metric": {}, "value": [1, "0.25"]}]) == 0.25

    def test_nan_in_data_renders_without_nan(self) -> None:
        data = fixture_20261201()
        assert data["slo_status"] is not None
        data["slo_status"]["availability"] = float("nan")
        view = view_of(data)
        for body in (render_text(view), render_html(view)):
            assert not re.search(r"\bnan\b", body, re.IGNORECASE)
        # The LLM input is strict JSON: NaN would make json.dumps(allow_nan=False) raise.
        json.dumps(_needs_you_input(data), allow_nan=False)


# ---------------------------------------------------------------------------
# Image-update alerts (F2)
# ---------------------------------------------------------------------------


class TestSplitAlerts:
    def test_rule_names(self) -> None:
        assert frozenset({"Container image stale", "App update available"}) == IMAGE_UPDATE_RULES

    def test_fixture_is_all_image_updates(self) -> None:
        assert split_alerts(fixture_20261201()["alerts"]) == (14, [])

    def test_mixed(self) -> None:
        alerts = AlertSummaryData(
            total_rules=5,
            active_alerts=3,
            alerts_by_severity={},
            active_alert_names=["HighCPU", "Container image stale", "DiskSpaceLow"],
        )
        assert split_alerts(alerts) == (1, ["HighCPU", "DiskSpaceLow"])

    def test_no_data(self) -> None:
        assert split_alerts(None) == (0, [])

    def test_image_alerts_only_in_the_footer(self) -> None:
        view = view_of(fixture_20261201())
        text, page = render_text(view), render_html(view)
        line = "14 image updates pending, in Monday's advisor digest."
        assert text.count(line) == 1
        assert page.count(html.escape(line)) == 1
        for body in (text, page):
            assert "Container image stale" not in body
            assert "App update available" not in body
        # The line sits after every section, in the footer.
        assert text.index("14 image updates pending") > text.index("Site traffic: not yet available.")
        assert page.index("14 image updates pending") > page.index("Site traffic: not yet available.")

    def test_no_footer_line_without_image_alerts(self) -> None:
        view = view_of(empty_data())
        assert "image updates pending" not in render_text(view)
        assert "image updates pending" not in render_html(view)


# ---------------------------------------------------------------------------
# The 2026-12-01 data as a fixture: layout A
# ---------------------------------------------------------------------------


class TestViewFromFixture:
    def test_title_subject_and_meta(self) -> None:
        view = view_of(fixture_20261201())
        assert view.title == "2 things need you"
        assert view.subject == "Week 50: 2 things need you"
        assert view.meta == "Weekly SRE report · Tue 8 Dec · covers Tue 1 – Tue 8 Dec"

    def test_status_board(self) -> None:
        rows = board(view_of(fixture_20261201()))
        assert list(rows) == ["Needs you", "Log errors", "Backups", "Claude cost", "Site traffic"]
        assert rows["Needs you"] == ("act", "2 items, below")
        assert rows["Log errors"] == ("act", "3,999 · down 53% · 2 new sources")
        assert rows["Backups"] == ("ok", "18 of 18 fresh · PBS 50% full")
        assert rows["Claude cost"] == ("ok", "$37.34 this week · below the $50 weekly threshold")
        assert rows["Site traffic"] == ("none", "not yet available")

    def test_log_errors_top_five(self) -> None:
        errors = view_of(fixture_20261201()).errors
        assert errors is not None
        assert (errors.total, errors.previous_total) == (3999, 8471)
        assert [r.service for r in errors.rows] == [
            "onecli",
            "alloy",
            "immichframe-proxy",
            "slskd",
            "library-webserver",
        ]
        assert [r.count for r in errors.rows] == ["1,115", "814", "761", "384", "182"]
        assert [r.bar for r in errors.rows] == [100, 73, 68, 34, 16]
        changes = [(r.change.text, r.change.tone, r.change.bold) for r in errors.rows if r.change]
        assert changes == [
            ("+266", "bad", False),
            ("−49", "good", False),
            ("new", "bad", True),
            ("−1,143", "good", False),
            ("new", "bad", True),
        ]
        assert errors.footnote == "+ 25 more services, 743 errors. Biggest drop: immich-server, 3,440 → 98."

    def test_backups(self) -> None:
        text = render_text(view_of(fixture_20261201()))
        assert "- All 18 fresh (14 containers, 4 VMs)." in text
        assert "- PBS datastore backups: 489 of 983 GB (50%)." in text

    def test_claude_cost_per_app(self) -> None:
        cost = view_of(fixture_20261201()).cost
        assert cost is not None
        assert cost.total == "$37.34"
        assert [(r.app, r.usd, r.bar) for r in cost.rows] == [
            ("journal", "$35.54", 100),
            ("sre-agent", "$1.74", 5),
            ("library", "$0.06", 1),
        ]

    def test_needs_you_names_the_library_login_and_the_frame_proxy(self) -> None:
        """Acceptance (W2): the email puts both 2026-12-01 problems under Needs you, before the detail."""
        view = view_of(fixture_20261201())
        text, page = render_text(view), render_html(view)
        needs_text = section(text, "## Needs you", "## Log errors")
        assert "Library can't reach Claude" in needs_text
        assert "Immich frame proxy can't reach Immich" in needs_text
        needs_html = section(page, "Needs you</div>", "Log errors")
        assert html.escape("Library can't reach Claude") in needs_html
        assert "Immich frame proxy" in needs_html

    def test_rule_fallback_on_the_fixture_names_both_too(self) -> None:
        items = rule_based_needs_you(fixture_20261201())
        assert [i.title for i in items] == [
            "immichframe-proxy: 761 errors, new this week.",
            "library-webserver: 182 errors, new this week.",
            "SRE agent component oauth_token was up 82.65% of the week.",
        ]
        assert "OAuth refresh token rejected (invalid_grant)" in items[1].action
        assert "Connection refused" in items[0].action

    def test_section_order_and_cuts(self) -> None:
        view = view_of(fixture_20261201())
        text = render_text(view)
        headings = [line for line in text.splitlines() if line.startswith("#")]
        assert [h.split(" (")[0] for h in headings] == [
            "# 2 things need you",
            "## Needs you",
            "## Log errors",
            "## Backups",
            "## Claude cost",
        ]
        assert text.index("Site traffic: not yet available.") > text.index("## Claude cost")
        page = render_html(view)
        anchors = (
            "2 things need you</div>",
            "Needs you</div>",
            "Log errors <span",
            "Backups</div>",
            "Claude cost <span",
            "Site traffic: not yet available.",
        )
        order = [page.index(s) for s in anchors]
        assert order == sorted(order)
        for body in (text, page):
            assert "SLO" not in body
            assert "Tool usage" not in body
            assert "token" not in body.lower()
            assert "P95" not in body

    def test_text_ends_with_sent_by(self) -> None:
        from src.report.generator import REPORT_SENT_BY

        view = view_of(fixture_20261201())
        assert render_text(view).rstrip().endswith(REPORT_SENT_BY)
        assert html.escape(REPORT_SENT_BY) in render_html(view)


# ---------------------------------------------------------------------------
# Status board colours
# ---------------------------------------------------------------------------


def _loki(
    total: int, previous: int | None, by_service: dict[str, int], prev_by: dict[str, int] | None
) -> LokiErrorSummary:
    data = LokiErrorSummary(errors_by_service=by_service, total_errors=total)
    if previous is not None:
        data["previous_total_errors"] = previous
    if prev_by is not None:
        data["previous_errors_by_service"] = prev_by
    return data


class TestStatusBoardColours:
    def test_needs_you(self) -> None:
        assert board(view_of(empty_data()))["Needs you"] == ("ok", "nothing")
        one = empty_data(needs_you=[{"title": "x", "action": "y"}])
        assert board(view_of(one))["Needs you"] == ("act", "1 item, below")

    def test_log_errors_green_when_falling(self) -> None:
        loki = _loki(90, 100, {"a": 90}, {"a": 100})
        assert board(view_of(empty_data(loki_errors=loki)))["Log errors"] == ("ok", "90 · down 10%")

    def test_log_errors_red_when_up_more_than_25_percent(self) -> None:
        loki = _loki(130, 100, {"a": 130}, {"a": 100})
        assert board(view_of(empty_data(loki_errors=loki)))["Log errors"] == ("act", "130 · up 30%")

    def test_log_errors_green_when_up_25_percent_or_less(self) -> None:
        loki = _loki(125, 100, {"a": 125}, {"a": 100})
        assert board(view_of(empty_data(loki_errors=loki)))["Log errors"][0] == "ok"

    def test_log_errors_red_for_a_new_source(self) -> None:
        loki = _loki(60, 100, {"a": 40, "b": 20}, {"a": 100})
        assert board(view_of(empty_data(loki_errors=loki)))["Log errors"] == ("act", "60 · down 40% · 1 new source")

    def test_a_new_source_below_ten_errors_is_not_counted(self) -> None:
        loki = _loki(43, 100, {"a": 40, "b": 3}, {"a": 100})
        assert board(view_of(empty_data(loki_errors=loki)))["Log errors"] == ("ok", "43 · down 57%")

    def test_log_errors_without_last_week(self) -> None:
        loki = _loki(43, None, {"a": 43}, None)
        assert board(view_of(empty_data(loki_errors=loki)))["Log errors"] == ("ok", "43 · no comparison with last week")

    def test_log_errors_up_from_zero(self) -> None:
        loki = _loki(5, 0, {"a": 5}, {})
        assert board(view_of(empty_data(loki_errors=loki)))["Log errors"] == ("act", "5 · up from 0")

    def test_backups_red_when_stale(self) -> None:
        data = fixture_20261201()
        assert data["backup_health"] is not None
        data["backup_health"]["backups"][0]["stale"] = True
        data["backup_health"]["backups"][0]["last_backup_ts"] = NOW_TS - 30 * 3600
        data["backup_health"]["stale_count"] = 1
        view = view_of(data)
        assert board(view)["Backups"] == ("act", "1 of 18 stale · PBS 50% full")
        text = render_text(view)
        assert "- 17 of 18 fresh." in text
        assert "- Stale: ct/100 (last 30 h ago)." in text

    def test_backups_red_when_datastore_over_85_percent(self) -> None:
        data = fixture_20261201()
        assert data["backup_health"] is not None
        data["backup_health"]["datastores"][0]["usage_percent"] = 90.2
        assert board(view_of(data))["Backups"] == ("act", "18 of 18 fresh · PBS 90% full")

    def test_datastore_sizes_in_mixed_units(self) -> None:
        backup = BackupHealthData(
            datastores=[
                DatastoreHealth(store="big", total_bytes=1_200 * 10**9, used_bytes=983 * 10**9, usage_percent=81.9),
                DatastoreHealth(store="huge", total_bytes=4_000 * 10**9, used_bytes=3_500 * 10**9, usage_percent=87.5),
            ],
            backups=[BackupGroupHealth(backup_type="vm", backup_id="1", last_backup_ts=0, backup_count=0, stale=True)],
            stale_count=1,
            total_count=1,
        )
        view = view_of(empty_data(backup_health=backup))
        text = render_text(view)
        assert "- PBS datastore big: 983 GB of 1.2 TB (82%)." in text
        assert "- PBS datastore huge: 3.5 of 4.0 TB (88%)." in text
        assert "- Stale: vm/1 (no backup yet)." in text
        assert board(view)["Backups"] == ("act", "1 of 1 stale · PBS 88% full")

    def test_backups_red_without_groups(self) -> None:
        data = empty_data(backup_health=BackupHealthData(datastores=[], backups=[], stale_count=0, total_count=0))
        assert board(view_of(data))["Backups"] == ("act", "no backup groups found")

    def test_claude_cost_red_over_threshold(self) -> None:
        cost = CostData(by_app={"journal": 60.0}, estimated_cost_usd=60.0)
        assert board(view_of(empty_data(cost=cost)))["Claude cost"] == (
            "act",
            "$60.00 this week · above the $50 weekly threshold",
        )
        assert board(view_of(empty_data(cost=cost), cost_warn_usd=75.5))["Claude cost"] == (
            "ok",
            "$60.00 this week · below the $75.50 weekly threshold",
        )

    def test_claude_cost_names_a_missing_source(self) -> None:
        cost = CostData(by_app={"sre-agent": 1.0}, estimated_cost_usd=1.0, missing=["LLM gateway"])
        row = board(view_of(empty_data(cost=cost)))["Claude cost"]
        assert row == ("ok", "$1.00 this week · below the $50 weekly threshold · LLM gateway: no data")

    def test_no_data_is_grey(self) -> None:
        rows = board(view_of(empty_data()))
        for label in ("Log errors", "Backups", "Claude cost", "Site traffic"):
            assert rows[label][0] == "none", label
        assert rows["Log errors"][1] == "no data"

    def test_dot_colours_in_html(self) -> None:
        page = render_html(view_of(fixture_20261201()))
        dots = re.findall(r"border-radius:5px;background:(#[0-9a-f]{6})", page)
        assert dots == ["#d92d20", "#d92d20", "#17b26a", "#17b26a", "#98a2b3"]


# ---------------------------------------------------------------------------
# Subject and title
# ---------------------------------------------------------------------------


class TestSubject:
    @pytest.mark.parametrize(
        ("count", "title", "subject"),
        [
            (0, "Nothing needs you", "Week 50: nothing needs you"),
            (1, "1 thing needs you", "Week 50: 1 thing needs you"),
            (2, "2 things need you", "Week 50: 2 things need you"),
        ],
    )
    def test_counts(self, count: int, title: str, subject: str) -> None:
        items = [{"title": f"t{i}", "action": "a"} for i in range(count)]
        view = view_of(empty_data(needs_you=items))
        assert (view.title, view.subject) == (title, subject)
        assert not view.subject.startswith("[SRE]")  # email.py adds the prefix

    def test_week_is_the_local_iso_week(self) -> None:
        # Sun 3 Jan 2027 23:30 in Amsterdam is still ISO week 53 of 2026; UTC already says 22:30.
        view = view_of(empty_data(generated_at="2027-01-03T22:30:00+00:00"))
        assert view.subject == "Week 53: nothing needs you"
        assert view.meta == "Weekly SRE report · Sun 3 Jan · covers Sun 27 Dec – Sun 3 Jan"


# ---------------------------------------------------------------------------
# The LLM's "needs you" JSON
# ---------------------------------------------------------------------------


class TestParseNeedsYou:
    def test_valid(self) -> None:
        assert parse_needs_you(json.dumps(LLM_ITEMS)) == [NeedsYouItem(**i) for i in LLM_ITEMS]

    def test_fenced(self) -> None:
        text = "```json\n" + json.dumps(LLM_ITEMS[:1]) + "\n```"
        assert parse_needs_you(text) == [NeedsYouItem(**LLM_ITEMS[0])]

    def test_prose_around_the_array(self) -> None:
        text = "Here you go:\n" + json.dumps(LLM_ITEMS[:1]) + "\nHope that helps."
        assert parse_needs_you(text) == [NeedsYouItem(**LLM_ITEMS[0])]

    def test_empty_list_means_nothing_needs_you(self) -> None:
        assert parse_needs_you("[]") == []

    def test_capped_at_three(self) -> None:
        items = [{"title": f"t{i}", "action": "a"} for i in range(5)]
        parsed = parse_needs_you(json.dumps(items))
        assert parsed is not None
        assert [i.title for i in parsed] == ["t0", "t1", "t2"]

    def test_bad_items_are_skipped_and_text_trimmed(self) -> None:
        items = [{"title": 3}, "x", {"title": "  Disk full.  ", "action": None}, {"title": ""}]
        assert parse_needs_you(json.dumps(items)) == [NeedsYouItem(title="Disk full.", action="")]

    def test_long_text_is_clipped(self) -> None:
        parsed = parse_needs_you(json.dumps([{"title": "x" * 500, "action": "y" * 500}]))
        assert parsed is not None
        assert len(parsed[0].title) <= 160
        assert len(parsed[0].action) <= 240

    @pytest.mark.parametrize(
        "garbage",
        [
            "Everything looks fine this week.",
            "[not json]",
            '{"title": "x", "action": "y"}',
            '[{"oops": 1}]',
            "",
            "Narrative unavailable — LLM call failed: [Errno 111] refused",
        ],
    )
    def test_garbage_is_none(self, garbage: str) -> None:
        assert parse_needs_you(garbage) is None


# ---------------------------------------------------------------------------
# Rule-based fallback
# ---------------------------------------------------------------------------


class TestRuleBasedNeedsYou:
    def test_nothing_when_all_data_is_missing(self) -> None:
        assert rule_based_needs_you(empty_data()) == []

    def test_stale_backups_come_first(self) -> None:
        data = fixture_20261201()
        assert data["backup_health"] is not None
        for group in data["backup_health"]["backups"][:2]:
            group["stale"] = True
        data["backup_health"]["stale_count"] = 2
        items = rule_based_needs_you(data)
        assert items[0].title == "2 backups are stale: ct/100, ct/101."
        assert len(items) == 3

    def test_full_datastore(self) -> None:
        backup = BackupHealthData(
            datastores=[DatastoreHealth(store="backups", total_bytes=100, used_bytes=90, usage_percent=90.0)],
            backups=[],
            stale_count=0,
            total_count=0,
        )
        items = rule_based_needs_you(empty_data(backup_health=backup))
        assert [i.title for i in items] == ["PBS datastore backups is 90% full."]

    def test_firing_alerts_except_image_updates(self) -> None:
        alerts = AlertSummaryData(
            total_rules=9,
            active_alerts=4,
            alerts_by_severity={},
            active_alert_names=["HighCPU", "Container image stale", "HighCPU", "DiskSpaceLow"],
        )
        items = rule_based_needs_you(empty_data(alerts=alerts))
        assert [i.title for i in items] == ["Grafana alerts firing: HighCPU (2), DiskSpaceLow."]

    def test_new_sources_need_ten_errors_and_last_week(self) -> None:
        small = _loki(13, 0, {"a": 3, "b": 10}, {})
        assert [i.title for i in rule_based_needs_you(empty_data(loki_errors=small))] == [
            "b: 10 errors, new this week."
        ]
        unknown = _loki(50, None, {"a": 50}, None)
        assert rule_based_needs_you(empty_data(loki_errors=unknown)) == []

    def test_components_below_99_5_percent(self) -> None:
        slo = SLOStatusData(
            p95_latency_seconds=None,
            tool_success_rate=None,
            llm_error_rate=None,
            availability=0.99,
            component_availability={"loki": 0.9996, "grafana": 0.9949, "nan": float("nan")},
        )
        items = rule_based_needs_you(empty_data(slo_status=slo))
        assert [i.title for i in items] == ["SRE agent component grafana was up 99.49% of the week."]


# ---------------------------------------------------------------------------
# The availability threshold (F5)
# ---------------------------------------------------------------------------


class TestDegradedThreshold:
    def test_only_components_below_99_95_reach_the_llm(self) -> None:
        payload = _needs_you_input(fixture_20261201())
        assert payload["components_below_99_95_percent"] == {"oauth_token": 0.8265}

    def test_99_94_is_degraded(self) -> None:
        data = fixture_20261201()
        assert data["slo_status"] is not None
        data["slo_status"]["component_availability"] = {"loki": 0.9994, "grafana": 0.9995}
        assert _needs_you_input(data)["components_below_99_95_percent"] == {"loki": 0.9994}


class TestNeedsYouInput:
    def test_compact_and_relevant(self) -> None:
        payload = _needs_you_input(fixture_20261201())
        assert set(payload) == {
            "period_days",
            "firing_alerts",
            "image_update_alerts_left_out",
            "agent_slo",
            "components_below_99_95_percent",
            "log_errors",
            "backups",
            "claude_cost_usd",
        }
        assert payload["firing_alerts"] == {}
        assert payload["image_update_alerts_left_out"] == 14
        log = payload["log_errors"]
        assert isinstance(log, dict)
        assert log["new_sources"] == ["immichframe-proxy", "library-webserver"]
        top = log["top_services"]
        assert isinstance(top, list)
        assert len(top) == 10
        assert top[4] == {
            "service": "library-webserver",
            "errors": 182,
            "last_week": 0,
            "latest_error": "OAuth refresh token rejected (invalid_grant)",
        }

    def test_missing_data_is_null(self) -> None:
        payload = _needs_you_input({"alerts": None})
        assert payload["log_errors"] is None
        assert payload["backups"] is None
        assert payload["agent_slo"] is None


# ---------------------------------------------------------------------------
# HTML safety: inline styles only, everything escaped
# ---------------------------------------------------------------------------


class TestHtmlSafety:
    @pytest.mark.parametrize("data", [fixture_20261201(), empty_data()], ids=["fixture", "empty"])
    def test_no_style_block_and_no_css_variables(self, data: ReportData) -> None:
        page = render_html(view_of(data))
        assert page.startswith("<!DOCTYPE html>")
        assert "<style" not in page.lower()
        assert "var(" not in page
        assert "class=" not in page

    def test_service_names_and_items_are_escaped(self) -> None:
        loki = _loki(30, 10, {"<script>x</script>": 30}, {"<script>x</script>": 10})
        cost = CostData(by_app={"<b>app</b>": 1.0}, estimated_cost_usd=1.0)
        items = [{"title": "Fix <img src=x>", "action": "Run `rm -rf <dir>` & check"}]
        page = render_html(view_of(empty_data(loki_errors=loki, cost=cost, needs_you=items)))
        assert "<script>" not in page
        assert "&lt;script&gt;x&lt;/script&gt;" in page
        assert "&lt;b&gt;app&lt;/b&gt;" in page
        assert "<img" not in page
        assert "Fix &lt;img src=x&gt;" in page
        # Backticks become code spans, their content escaped.
        assert re.search(r"<code [^>]*>rm -rf &lt;dir&gt;</code> &amp; check", page)

    def test_subject_is_escaped_in_the_title_element(self) -> None:
        page = render_html(view_of(fixture_20261201()))
        assert "<title>Week 50: 2 things need you</title>" in page


# ---------------------------------------------------------------------------
# Missing data and the rule-based note
# ---------------------------------------------------------------------------


class TestMissingData:
    def test_every_section_says_no_data(self) -> None:
        view = view_of(empty_data())
        text = render_text(view)
        assert "# Nothing needs you" in text
        assert "Nothing needs you this week." in text
        assert "No data: Loki did not answer or is not configured." in text
        assert "No data: PBS did not answer or is not configured." in text
        assert "No data: Prometheus did not answer." in text
        assert "Site traffic: not yet available." in text
        page = render_html(view)
        assert "Site traffic: not yet available." in page

    def test_rules_note_when_claude_did_not_write_the_list(self) -> None:
        data = fixture_20261201(needs_you=[{"title": "x", "action": "y"}], source="rules")
        view = view_of(data)
        note = "Claude could not write this list; it comes from fixed rules."
        assert note in render_text(view)
        assert note in render_html(view)
        assert note not in render_text(view_of(fixture_20261201()))

    def test_no_errors_logged(self) -> None:
        loki = _loki(0, 4, {}, {"a": 4})
        text = render_text(view_of(empty_data(loki_errors=loki)))
        assert "No errors logged this week." in text


# ---------------------------------------------------------------------------
# Site traffic: the W3/W4 slot, rendered from a fake TrafficData
# ---------------------------------------------------------------------------


def _traffic() -> TrafficData:
    return TrafficData(
        sites=[
            TrafficSite(site="blog", visitors=96, page_loads=171, visitors_last_week=81, source="cloudflare"),
            TrafficSite(site="apps", visitors=42, page_loads=58, visitors_last_week=32, source="traefik"),
            TrafficSite(site="parkahead", visitors=29, page_loads=40, visitors_last_week=None, source="cloudflare"),
            TrafficSite(site="sre", visitors=8, page_loads=12, visitors_last_week=5, source="traefik"),
            TrafficSite(site="<x>", visitors=0, page_loads=0, visitors_last_week=0, source="traefik"),
        ],
        total_visitors=214,
        total_visitors_last_week=191,
        referrers=[Referrer(host="google.com", count=38), Referrer(host="github.com", count=9)],
    )


class TestTrafficRender:
    def test_board_row_is_grey(self) -> None:
        rows = board(view_of(empty_data(), traffic=_traffic()))
        assert rows["Site traffic"] == ("none", "214 visitors · up 12% · busiest: blog")

    def test_rows(self) -> None:
        traffic = view_of(empty_data(), traffic=_traffic()).traffic
        assert traffic is not None
        assert [(r.site, r.visitors, r.page_loads, r.bar, r.change) for r in traffic.rows] == [
            ("blog", "96", "171", 100, "+19%"),
            ("apps", "42", "58", 44, "+31%"),
            ("parkahead", "29", "40", 30, "new"),
            ("sre", "8", "12", 8, "+3"),
            ("<x>", "0", "0", 1, "±0"),
        ]
        assert traffic.came_from == "google.com 38, github.com 9"

    def test_rendered(self) -> None:
        view = view_of(empty_data(), traffic=_traffic())
        note = (
            "The sites behind Traefik are counted from its access log; the blog and Parkahead from Cloudflare Web "
            "Analytics, which misses visitors with ad blockers. Your home connection is left out of both."
        )
        text, page = render_text(view), render_html(view)
        assert "- blog: 96 visitors, 171 pages (+19%)" in text
        assert "Came from: google.com 38, github.com 9" in text
        assert note in text
        assert "<b>Came from:</b> google.com 38, github.com 9" in page
        assert html.escape(note) in page
        assert "&lt;x&gt;" in page
        assert "not yet available" not in page
        # Traffic changes stay grey: no red or green text in the traffic table.
        table = page[page.rindex("Site traffic") : page.index("Came from")]
        assert "#b42318" not in table
        assert "#067647" not in table

    def test_traefik_only_note(self) -> None:
        traffic = _traffic()
        only = TrafficData(
            sites=[s for s in traffic.sites if s.source == "traefik"],
            total_visitors=50,
            total_visitors_last_week=None,
            referrers=[],
        )
        view = view_of(empty_data(), traffic=only)
        text = render_text(view)
        assert "Counted from the Traefik log. Your home connection is left out." in text
        assert "Came from" not in text
        assert board(view)["Site traffic"] == ("none", "50 visitors · busiest: apps")


# ---------------------------------------------------------------------------
# Memory store: next week's comparison still reads the archived data
# ---------------------------------------------------------------------------


class TestArchivedMetrics:
    def test_extract_report_metrics_reads_the_new_shape(self) -> None:
        metrics = _extract_report_metrics(json.dumps(dict(fixture_20261201()), default=str))
        assert metrics == {
            "active_alerts": 14,
            "slo_failures": 1,
            "total_log_errors": 3999,
            "estimated_cost": 37.34,
        }


# ---------------------------------------------------------------------------
# Pure helpers kept from the old module
# ---------------------------------------------------------------------------


class TestNormalizeServiceName:
    def test_hyphen_to_underscore(self) -> None:
        assert _normalize_service_name("node-exporter") == "node_exporter"

    def test_already_underscore(self) -> None:
        assert _normalize_service_name("node_exporter") == "node_exporter"

    def test_no_separator(self) -> None:
        assert _normalize_service_name("traefik") == "traefik"


class TestAggregateByNormalizedName:
    def test_merges_hyphen_underscore_variants(self) -> None:
        raw = {"node_exporter": 500, "node-exporter": 14, "traefik": 10}
        merged = _aggregate_by_normalized_name(raw)
        assert merged == {"node_exporter": 514, "traefik": 10}

    def test_no_duplicates_unchanged(self) -> None:
        raw = {"traefik": 10, "jellyfin": 5}
        assert _aggregate_by_normalized_name(raw) == raw

    def test_empty(self) -> None:
        assert _aggregate_by_normalized_name({}) == {}


class TestIsEmailConfigured:
    def test_all_fields_set(self, mock_settings: Any) -> None:
        assert is_email_configured() is True

    def test_missing_host(self, mock_settings: Any) -> None:
        mock_settings.smtp_host = ""
        assert is_email_configured() is False

    def test_missing_username(self, mock_settings: Any) -> None:
        mock_settings.smtp_username = ""
        assert is_email_configured() is False

    def test_missing_password(self, mock_settings: Any) -> None:
        mock_settings.smtp_password = ""
        assert is_email_configured() is False

    def test_missing_recipient(self, mock_settings: Any) -> None:
        mock_settings.report_recipient_email = ""
        assert is_email_configured() is False


# ---------------------------------------------------------------------------
# Tool success excludes client errors
# ---------------------------------------------------------------------------

# Calls in the window by (tool_name, status). invalid_args and unknown_tool are the client's mistakes.
_TOOL_CALLS: dict[tuple[str, str], float] = {
    ("prometheus_instant_query", "success"): 95.0,
    ("prometheus_instant_query", "timeout"): 1.0,
    ("prometheus_instant_query", "invalid_args"): 40.0,
    ("grafana_get_alerts", "error"): 3.0,
    ("grafana_get_alerts", "internal"): 1.0,
    ("unknown", "unknown_tool"): 10.0,
}
_SELECTOR = re.compile(r"sre_assistant_tool_calls_total(?:\{([^}]*)\})?\[")
_MATCHER = re.compile(r'(\w+)(=~|!~|!=|=)"([^"]*)"')


def _matches(op: str, actual: str, wanted: str) -> bool:
    if op == "=":
        return actual == wanted
    if op == "!=":
        return actual != wanted
    hit = re.fullmatch(wanted, actual) is not None
    return hit if op == "=~" else not hit


def _fake_prometheus(request: httpx.Request) -> httpx.Response:
    """Answer ``sum(increase(sre_assistant_tool_calls_total{...}[w]))`` from ``_TOOL_CALLS``."""
    query = request.url.params["query"]
    selector = _SELECTOR.search(query)
    result: list[dict[str, object]] = []
    if selector:
        matchers = _MATCHER.findall(selector.group(1) or "")
        total = sum(
            value
            for (tool, status), value in _TOOL_CALLS.items()
            if all(_matches(op, {"tool_name": tool, "status": status}[name], wanted) for name, op, wanted in matchers)
        )
        result = [{"metric": {}, "value": [1708300000, str(total)]}]
    return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": result}})


@pytest.mark.integration
class TestToolSuccessExcludesClientErrors:
    @respx.mock
    async def test_report_tool_success_excludes_client_errors(self, mock_settings: Any) -> None:
        """95 successes over the 100 calls that were not client mistakes: 95%, not 1 - 3/150."""
        respx.get("http://prometheus.test:9090/api/v1/query").mock(side_effect=_fake_prometheus)

        result = await _collect_slo_status(7)

        assert result["tool_success_rate"] == pytest.approx(0.95)


# ---------------------------------------------------------------------------
# Scheduler: the cron's weekday numbering (F6)
# ---------------------------------------------------------------------------


async def test_report_cron_runs_in_user_timezone(mock_settings: Any, caplog: pytest.LogCaptureFixture) -> None:
    import logging

    import src.report.scheduler as sched_mod

    mock_settings.report_schedule_cron = "0 8 * * 1"
    mock_settings.user_timezone = "Pacific/Auckland"
    mock_settings.upgrade_advisor_cron = ""
    with caplog.at_level(logging.INFO, logger="src.report.scheduler"):
        sched_mod.start_scheduler()
    try:
        assert sched_mod._scheduler is not None
        job = sched_mod._scheduler.get_job("weekly_report")
        assert job is not None
        assert str(job.trigger.timezone) == mock_settings.user_timezone
        assert "Pacific/Auckland" in caplog.text
    finally:
        sched_mod.stop_scheduler()


@pytest.mark.parametrize("cron", ["0 20 * * 1", "0 20 * * tue"])
def test_report_cron_weekday_1_is_tuesday(cron: str) -> None:
    """APScheduler 3's from_crontab numbers weekdays from Monday = 0, so ``1`` is Tuesday (docs/architecture.md)."""
    from apscheduler.triggers.cron import CronTrigger  # type: ignore[import-untyped]

    amsterdam = ZoneInfo(TZ)
    trigger = CronTrigger.from_crontab(cron, timezone=amsterdam)
    fire = trigger.get_next_fire_time(None, datetime(2026, 12, 7, 9, 0, tzinfo=amsterdam))  # a Monday
    assert fire == datetime(2026, 12, 8, 20, 0, tzinfo=amsterdam)


class TestNeedsYouTitleEndsItsSentence:
    """A title without closing punctuation (as Claude sometimes writes it) still reads as its own sentence."""

    ITEM = {"title": "mikrotik_exporter is failing to query wifi", "action": "Check interface index 3."}

    def test_text_body_adds_a_full_stop(self) -> None:
        text = render_text(view_of(empty_data(needs_you=[self.ITEM])))
        assert "1. **mikrotik_exporter is failing to query wifi.** Check interface index 3." in text

    def test_html_body_adds_a_full_stop(self) -> None:
        html_body = render_html(view_of(empty_data(needs_you=[self.ITEM])))
        assert "mikrotik_exporter is failing to query wifi.</b> Check interface index 3." in html_body

    def test_existing_punctuation_is_kept(self) -> None:
        item = {"title": "Is the proxy down?", "action": "Look."}
        assert "1. **Is the proxy down?** Look." in render_text(view_of(empty_data(needs_you=[item])))
