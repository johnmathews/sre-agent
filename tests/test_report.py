"""Unit tests for the report module: the view model, both renderers, the "needs you" list and the pure helpers.

Pure functions, no I/O, except the respx-mocked SLI query test and the scheduler's cron test.
"""

import html
import json
import re
from datetime import UTC, datetime, timedelta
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
    CountryCount,
    NeedsYouItem,
    Part,
    Referrer,
    ReportView,
    TrafficData,
    TrafficSite,
    build_view,
    finite,
    log_status,
    log_statuses,
    render_html,
    render_text,
    split_alerts,
    strip_levels,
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

    def test_image_alerts_are_never_shown(self) -> None:
        """The Image updates section reads the exporter; the Grafana image alerts appear nowhere (F2)."""
        view = view_of(fixture_20261201())
        for body in (render_text(view), render_html(view)):
            assert "Container image stale" not in body
            assert "App update available" not in body
            assert "image updates pending" not in body
            assert "advisor digest" not in body


# ---------------------------------------------------------------------------
# The 2026-12-01 data as a fixture: layout A
# ---------------------------------------------------------------------------


class TestViewFromFixture:
    def test_title_subject_and_meta(self) -> None:
        view = view_of(fixture_20261201())
        assert view.title == "2 things"
        assert view.subject == "Week 50: 2 things"
        assert view.meta == "Weekly SRE report · Tue 8 Dec · covers Tue 1 – Tue 8 Dec"

    def test_status_board(self) -> None:
        rows = board(view_of(fixture_20261201()))
        # Green first, grey next, red last; no "Needs you" row, the title counts those.
        assert list(rows) == ["Data storage", "Claude cost", "Image updates", "Site traffic", "Log errors"]
        assert rows["Log errors"] == ("act", "3,999 · down 53% · 2 new sources")
        assert rows["Data storage"] == ("ok", "18 of 18 backups fresh · fullest: backups (PBS) 50%")
        assert rows["Image updates"] == ("none", "no data")
        assert rows["Claude cost"] == ("ok", "$37.34 this week · below the $50 weekly threshold")
        assert rows["Site traffic"] == ("none", "no data")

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
        # This fixture has no timelines (as when the range query fails): no strip, status "—", no strip key.
        assert all(r.strip is None and r.status is None and r.status_text is None for r in errors.rows)

    def test_data_storage(self) -> None:
        text = render_text(view_of(fixture_20261201()))
        assert "- All 18 backups fresh (14 containers, 4 VMs)." in text
        assert "- backups (PBS): 50% full, 489 of 983 GB" in text
        # The fixture has no NAS or Proxmox numbers (collected since 2026-12-08).
        assert "No data from TrueNAS and Proxmox." in text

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
            "# 2 things",
            "## Needs you",
            "## Image updates",
            "## Log errors",
            "## Data storage",
            "## Disk spindowns",
            "## Power",
            "## Claude cost",
            "## Site traffic",
        ]
        page = render_html(view)
        anchors = (
            "2 things</div>",
            "Needs you</div>",
            "Image updates</div>",
            "Log errors <span",
            "Data storage</div>",
            "Disk spindowns</div>",
            "Power</div>",
            "Claude cost <span",
            "Site traffic</div>",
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
    def test_no_needs_you_row(self) -> None:
        """The title already counts the items (John, 2026-12-08)."""
        one = empty_data(needs_you=[{"title": "x", "action": "y"}])
        assert "Needs you" not in board(view_of(one))
        assert "Needs you" not in board(view_of(empty_data()))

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
        assert board(view)["Data storage"] == ("act", "1 of 18 backups stale · fullest: backups (PBS) 50%")
        text = render_text(view)
        assert "- 17 of 18 backups fresh." in text
        assert "- Stale: ct/100 (last 30 h ago)." in text

    def test_backups_red_when_datastore_over_85_percent(self) -> None:
        data = fixture_20261201()
        assert data["backup_health"] is not None
        data["backup_health"]["datastores"][0]["usage_percent"] = 90.2
        assert board(view_of(data))["Data storage"] == ("act", "18 of 18 backups fresh · fullest: backups (PBS) 90%")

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
        assert "- big (PBS): 82% full, 983 GB of 1.2 TB" in text
        assert "- huge (PBS): 88% full, 3.5 of 4.0 TB" in text
        assert "- Stale: vm/1 (no backup yet)." in text
        assert board(view)["Data storage"] == ("act", "1 of 1 backups stale · fullest: huge (PBS) 88%")

    def test_backups_red_without_groups(self) -> None:
        data = empty_data(backup_health=BackupHealthData(datastores=[], backups=[], stale_count=0, total_count=0))
        assert board(view_of(data))["Data storage"] == ("act", "no backup groups found")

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
        for label in ("Log errors", "Data storage", "Image updates", "Claude cost", "Site traffic"):
            assert rows[label][0] == "none", label
        assert rows["Log errors"][1] == "no data"

    def test_dot_colours_in_html(self) -> None:
        page = render_html(view_of(fixture_20261201()))
        dots = re.findall(r"border-radius:5px;background:(#[0-9a-f]{6})", page)
        # Green, green, grey, grey, red: the board runs from green to red.
        assert dots == ["#17b26a", "#17b26a", "#98a2b3", "#98a2b3", "#d92d20"]


# ---------------------------------------------------------------------------
# Subject and title
# ---------------------------------------------------------------------------


class TestSubject:
    @pytest.mark.parametrize(
        ("count", "title", "subject"),
        [
            (0, "Nothing needs you", "Week 50: nothing needs you"),
            (1, "1 thing", "Week 50: 1 thing"),
            (2, "2 things", "Week 50: 2 things"),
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
            "disks_percent_used",
            "image_updates_waiting_for_john",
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
        assert "<title>Week 50: 2 things</title>" in page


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
        assert "No data: PBS, TrueNAS and Proxmox did not answer or are not configured." in text
        assert "No data: Prometheus did not answer." in text
        assert "## Site traffic\n\nNo data: Loki did not answer or is not configured." in text
        page = render_html(view)
        assert "Site traffic</div>" in page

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
# Site traffic: Traefik and Cloudflare rows, rendered from a fake TrafficData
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
        cloudflare="ok",
        home_configured=True,
        home_visitors=3,
        countries=[CountryCount("Netherlands", 150), CountryCount("Germany", 61)],
    )


class TestTrafficRender:
    def test_board_row_is_grey(self) -> None:
        rows = board(view_of(empty_data(), traffic=_traffic()))
        # Traefik's distinct visitors only: Cloudflare's visits are another unit, so the blog is never "busiest".
        # No home count and no change on last week (John, 2026-12-08).
        assert rows["Site traffic"] == ("none", "214 visitors · busiest: apps")

    def test_rows(self) -> None:
        traffic = view_of(empty_data(), traffic=_traffic()).traffic
        assert traffic is not None
        # Traefik rows by visitors, then the Cloudflare rows in their configured order, all on one bar scale.
        assert [(r.site, r.visitors, r.page_loads, r.bar, r.cloudflare) for r in traffic.rows] == [
            ("apps", "42", "58", 44, False),
            ("sre", "8", "12", 8, False),
            ("<x>", "0", "0", 1, False),
            ("blog", "96", "171", 100, True),
            ("parkahead", "29", "40", 30, True),
        ]

    def test_rendered(self) -> None:
        view = view_of(empty_data(), traffic=_traffic())
        note = (
            "Counted from the Traefik log, your home connection included. CF: counted by Cloudflare Web Analytics, "
            "in visits, not visitors. It misses ad blockers and never counts the household (AdGuard blocks its beacon)."
        )
        text, page = render_text(view), render_html(view)
        assert "- blog (CF): 96 visits, 171 pages\n" in text
        assert "- apps: 42 visitors, 58 pages\n" in text
        assert note in text
        assert html.escape(note) in page
        assert "&lt;x&gt;" in page
        assert page.count("No data: Loki did not answer") == 1  # the log errors' line, not the traffic's
        # Cut on 2026-12-08: the change column, the home count, the countries and where visitors came from.
        for body in (text, page):
            for gone in ("vs last", "Came from", "google.com", "home</span>", "Outside home", "Netherlands", "+31%"):
                assert gone not in body, gone
        table = page[page.rindex("Site traffic") :]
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
        assert "Counted from the Traefik log, your home connection included.\n" in text
        assert "CF:" not in text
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


# ---------------------------------------------------------------------------
# W7: is each log-error source still happening? Statuses, strips, board row, needs you
# ---------------------------------------------------------------------------

END = datetime.fromisoformat(GENERATED_AT)  # Tue 8 Dec 19:00 UTC, on the hour
HOURS = 168


def _hour_index(start: datetime) -> int:
    """Index, in a 7-day hourly timeline ending at END, of the hour that starts at *start*."""
    return HOURS - int((END - start).total_seconds() // 3600)


def _hours(blocks: dict[str, int], *, one_hour: bool = False) -> list[int]:
    """An hourly timeline from 6-hour counts keyed by the block's UTC start ("MM-DD HH"), spread evenly over its six
    hours or, with *one_hour*, all in its first hour. Hours outside the window are dropped."""
    out = [0] * HOURS
    for label, count in blocks.items():
        month_day, hour = label.split()
        month, day = month_day.split("-")
        start = datetime(2026, int(month), int(day), int(hour), tzinfo=UTC)
        shares = [count] if one_hour else [count // 6 + (1 if i < count % 6 else 0) for i in range(6)]
        for offset, share in enumerate(shares):
            index = _hour_index(start + timedelta(hours=offset))
            if 0 <= index < HOURS:
                out[index] += share
    return out


def _at(*hours_before_end: int, count: int = 1) -> list[int]:
    """A timeline with *count* errors in each hour that ends the given number of hours before END (0 = last hour)."""
    out = [0] * HOURS
    for before in hours_before_end:
        out[HOURS - 1 - before] = count
    return out


# Real 6-hour counts from Loki, 1-8 Dec 2026 (the mockup's generator), keyed by UTC block start.
MIKROTIK = {
    "12-03 12": 158, "12-05 00": 672, "12-05 06": 720, "12-05 12": 720, "12-05 18": 237, "12-06 18": 256,
    "12-07 00": 720, "12-07 06": 720, "12-07 12": 720, "12-07 18": 720, "12-08 00": 720, "12-08 06": 720,
    "12-08 12": 427,
}  # fmt: skip
SRE_DEMO_LOKI = {
    "12-04 00": 1, "12-05 00": 44, "12-05 06": 444, "12-05 12": 1429, "12-05 18": 545, "12-07 00": 489,
    "12-08 00": 487,
}  # fmt: skip
ONECLI = {
    "12-01 18": 18, "12-02 00": 166, "12-02 06": 6, "12-02 12": 80, "12-02 18": 218, "12-03 00": 84, "12-03 06": 10,
    "12-03 12": 675, "12-03 18": 22, "12-04 00": 39, "12-04 06": 12, "12-04 12": 433, "12-04 18": 24, "12-05 00": 18,
    "12-05 06": 10, "12-05 12": 212, "12-05 18": 56, "12-06 00": 4, "12-06 12": 18, "12-06 18": 12, "12-07 00": 43,
    "12-07 06": 6, "12-07 12": 270, "12-07 18": 26, "12-08 00": 24, "12-08 12": 12,
}  # fmt: skip
ALLOY = {
    "12-01 18": 4, "12-02 00": 180, "12-02 06": 43, "12-02 12": 74, "12-02 18": 77, "12-03 00": 111, "12-03 06": 29,
    "12-03 12": 42, "12-03 18": 201, "12-04 00": 191, "12-04 06": 45, "12-04 12": 212, "12-04 18": 30, "12-05 00": 80,
    "12-05 06": 33, "12-05 12": 160, "12-05 18": 70, "12-06 00": 38, "12-06 12": 54, "12-06 18": 124, "12-07 00": 205,
    "12-07 06": 69, "12-07 12": 177, "12-07 18": 24, "12-08 00": 70, "12-08 06": 6, "12-08 12": 82,
}  # fmt: skip
# Last seen Thu 3 Dec 06:00 UTC = 07:00 CET.
JOURNAL_SERVER = {"12-02 00": 44, "12-02 12": 68, "12-02 18": 2, "12-03 06": 16}


def _slskd() -> list[int]:
    """382 errors in 21 hours, one hour in eight, the last 4 hours before the end: its usual week."""
    out = [0] * HOURS
    for n, index in enumerate(range(3, HOURS, 8)):
        out[index] = 19 if n < 4 else 18
    return out


def fixture_20261208_logs() -> LokiErrorSummary:
    """The log errors of 1-8 Dec 2026: four red sources, slskd at its usual level, journal-server new but stopped."""
    timelines = {
        "mikrotik_exporter": _hours(MIKROTIK),
        "sre-demo-loki": _hours(SRE_DEMO_LOKI, one_hour=True),
        "onecli": _hours(ONECLI),
        "alloy": _hours(ALLOY),
        "slskd": _slskd(),
        "journal-server": _hours(JOURNAL_SERVER, one_hour=True),
    }
    counts = {service: sum(hourly) for service, hourly in timelines.items()}
    current = {**counts, "library-worker": 72, "immich-server": 16, **_rest(current=True)}
    previous = {
        "onecli": round(counts["onecli"] / 2.31),
        "alloy": round(counts["alloy"] / 3.34),
        "slskd": 371,
        "library-worker": 80,
        "immich-server": 16,
        **_rest(current=False),
    }
    return LokiErrorSummary(
        errors_by_service=current,
        total_errors=sum(current.values()),
        previous_total_errors=sum(previous.values()),
        previous_errors_by_service=previous,
        error_samples={"mikrotik_exporter": "failed to query wifi: interface 3"},
        timelines=timelines,
        timeline_end=GENERATED_AT,
    )


def _statuses() -> dict[str, tuple[str, str | None]]:
    return {s: (st.state, st.reason) for s, st in log_statuses(fixture_20261208_logs()).items()}


class TestLogStatusRules:
    def test_the_1_to_8_december_data(self) -> None:
        """Acceptance (W7): four red, slskd grey, journal-server stopped."""
        statuses = _statuses()
        assert statuses["mikrotik_exporter"] == ("red", "new")
        assert statuses["sre-demo-loki"] == ("red", "new")
        assert statuses["onecli"] == ("red", "up 131%")
        assert statuses["alloy"] == ("red", "up 234%")
        assert statuses["slskd"] == ("grey", "usual level")
        assert statuses["journal-server"] == ("stopped", None)

    def test_stopped_service_last_seen(self) -> None:
        status = log_statuses(fixture_20261208_logs())["journal-server"]
        assert status.last_seen == datetime(2026, 12, 3, 6, tzinfo=UTC)
        assert status.first_seen == datetime(2026, 12, 2, 0, tzinfo=UTC)

    def test_an_error_exactly_24_hours_ago_is_stopped(self) -> None:
        """The hour that ended exactly 24 h before the end is outside the last 24 h."""
        status = log_status(10, 10, _at(24), END)
        assert status is not None
        assert status.state == "stopped"
        assert status.last_seen == END - timedelta(hours=25)

    def test_an_error_in_the_last_24_hours_is_still_happening(self) -> None:
        status = log_status(10, 10, _at(23), END)
        assert status is not None
        assert status.state != "stopped"

    def test_end_between_hours_counts_the_hour_that_overlaps_the_last_24(self) -> None:
        """Loki stamps each hour at its end, on the clock hour: with the end at 19:20, the hour 19:00-20:00 is the last
        one, and the hour ending at 20:00 the day before still overlaps the last 24 h."""
        end = END + timedelta(minutes=20)
        hourly = [0] * HOURS
        hourly[HOURS - 25] = 5  # ends at 20:00 the day before: 23 h 20 min before the end
        status = log_status(5, 5, hourly, end)
        assert status is not None
        assert status.state == "grey"
        assert status.last_seen == datetime(2026, 12, 7, 19, tzinfo=UTC)
        hourly = [0] * HOURS
        hourly[HOURS - 26] = 5  # ends at 19:00 the day before: 24 h 20 min before the end
        stopped = log_status(5, 5, hourly, end)
        assert stopped is not None
        assert stopped.state == "stopped"

    def test_new_is_red(self) -> None:
        status = log_status(10, 0, _at(1, 2, count=5), END)
        assert status is not None
        assert (status.state, status.reason) == ("red", "new")

    def test_new_below_ten_errors_is_not_new(self) -> None:
        status = log_status(9, 0, _at(1, 2, 3), END)
        assert status is not None
        assert (status.state, status.reason) == ("grey", None)

    def test_up_more_than_half_is_red(self) -> None:
        status = log_status(151, 100, _at(1, count=151), END)
        assert status is not None
        assert (status.state, status.reason) == ("red", "up 51%")

    def test_up_exactly_half_is_the_usual_level(self) -> None:
        status = log_status(150, 100, _at(1, count=150), END)
        assert status is not None
        assert (status.state, status.reason) == ("grey", "usual level")

    def test_constant_is_red(self) -> None:
        """Errors in 75% of the hours since first seen: 3 hours in 4, from 40 hours before the end."""
        hourly = [0] * HOURS
        for index in range(HOURS - 40, HOURS):
            hourly[index] = 0 if index % 4 == 0 else 2
        status = log_status(sum(hourly), sum(hourly), hourly, END)
        assert status is not None
        assert (status.state, status.reason) == ("red", "constant")

    def test_just_under_constant_is_the_usual_level(self) -> None:
        hourly = [0] * HOURS
        for index in range(HOURS - 40, HOURS):
            hourly[index] = 0 if index % 4 == 0 or index == HOURS - 2 else 2
        status = log_status(sum(hourly), sum(hourly), hourly, END)
        assert status is not None
        assert (status.state, status.reason) == ("grey", "usual level")

    def test_constant_needs_six_hours(self) -> None:
        """Every hour for the last 5 hours is too short to call constant."""
        status = log_status(5, 5, _at(0, 1, 2, 3, 4), END)
        assert status is not None
        assert status.state == "grey"
        six = log_status(6, 6, _at(0, 1, 2, 3, 4, 5), END)
        assert six is not None
        assert (six.state, six.reason) == ("red", "constant")

    def test_last_week_unknown_leaves_only_constant(self) -> None:
        status = log_status(500, None, _at(1, count=500), END)
        assert status is not None
        assert (status.state, status.reason) == ("grey", None)

    def test_an_empty_timeline_has_no_status(self) -> None:
        assert log_status(10, 0, [0] * HOURS, END) is None

    def test_no_timelines_means_no_statuses(self) -> None:
        assert log_statuses(fixture_20261201()["loki_errors"]) == {}
        assert log_statuses(None) == {}


class TestStrip:
    def test_a_week_is_28_blocks_of_6_hours(self) -> None:
        hourly = [0] * HOURS
        hourly[0] = 1  # first block, small
        hourly[HOURS - 1] = 40  # last block, the peak
        hourly[HOURS - 7] = 20  # second-to-last block, half the peak
        levels = strip_levels(hourly)
        assert len(levels) == 28
        assert levels[0] == 1
        assert levels[-1] == 5
        assert levels[-2] == 3
        assert levels[1:-2] == (0,) * 25

    def test_scaled_to_the_services_own_peak(self) -> None:
        assert strip_levels(_at(0, count=4)) == strip_levels(_at(0, count=4000))

    def test_all_zero(self) -> None:
        assert strip_levels([0] * HOURS) == (0,) * 28

    def test_html_cells_ramp_and_divider(self) -> None:
        view = view_of(empty_data(loki_errors=fixture_20261208_logs()))
        page = render_html(view)
        errors = section(page, "Log errors <span", "Data storage</div>")
        strip_table = '<table role="presentation" style="border-collapse:collapse;border:1px solid #d0d5dd;'
        strips = re.findall(re.escape(strip_table) + r'[^"]*"><tr>(.*?)</tr></table>', errors)
        assert len(strips) == 5
        for strip in strips:
            cells = re.findall(r"<td style=\"([^\"]*)\"></td>", strip)
            assert len(cells) == 28
            assert all("width:7px;height:14px;" in c for c in cells)
            dividers = [i for i, c in enumerate(cells) if "border-left:1px solid #98a2b3;" in c]
            assert dividers == [24]
            colours = {re.search(r"background:(#[0-9a-f]{6})", c).group(1) for c in cells}  # type: ignore[union-attr]
            assert colours <= {"#ffffff", "#e4e7ec", "#c0c5ce", "#8a93a3", "#475467", "#1d2939"}
            assert "#1d2939" in colours  # every strip reaches its own peak
        assert "6-hour blocks" not in errors  # the strip key went on 2026-12-08

    def test_all_zero_strip_is_white(self) -> None:
        loki = _loki(5, 5, {"a": 5}, {"a": 5})
        loki["timelines"] = {"a": [0] * HOURS}
        loki["timeline_end"] = GENERATED_AT
        page = render_html(view_of(empty_data(loki_errors=loki)))
        cells = re.findall(r"<td style=\"width:7px;height:14px;padding:0;background:(#[0-9a-f]{6});", page)
        assert cells == ["#ffffff"] * 28


class TestLogErrorsWithStatus:
    def test_rows_count_and_status(self) -> None:
        errors = view_of(empty_data(loki_errors=fixture_20261208_logs())).errors
        assert errors is not None
        rows = [(r.service, r.count, r.status.text if r.status else None) for r in errors.rows]
        # No reason (new, up 131%, usual level) since 2026-12-08: the colour still marks new, rising or constant.
        assert rows == [
            ("mikrotik_exporter", "7,510", "Unresolved"),
            ("sre-demo-loki", "3,439", "Unresolved"),
            ("onecli", "2,495", "Unresolved"),
            ("alloy", "2,430", "Unresolved"),
            ("slskd", "382", "Unresolved"),
        ]
        tones = [(r.status.tone, r.status.bold) for r in errors.rows if r.status]
        assert tones == [("bad", True)] * 4 + [("muted", False)]
        assert all(r.strip is not None and len(r.strip) == 28 for r in errors.rows)
        # No line for the other services and no biggest drop.
        page = render_html(view_of(empty_data(loki_errors=fixture_20261208_logs())))
        assert "more services" not in page
        assert "Biggest drop" not in page

    def test_stopped_row_is_green(self) -> None:
        loki = _loki(40, 20, {"journal-server": 30, "b": 10}, {"journal-server": 20, "b": 10})
        loki["timelines"] = {"journal-server": _hours(JOURNAL_SERVER, one_hour=True), "b": _at(2, count=10)}
        loki["timeline_end"] = GENERATED_AT
        view = view_of(empty_data(loki_errors=loki))
        assert view.errors is not None
        status = view.errors.rows[0].status
        # Resolved or unresolved, nothing more (John, 2026-12-08): the "last seen" time went with "Stopped".
        assert status == Part("Resolved", "good")
        text = render_text(view)
        assert "- journal-server (resolved): 30\n" in text
        assert "- b (unresolved): 10\n" in text
        assert ">Resolved<" in render_html(view) and "last seen" not in render_html(view)

    def test_text_rows(self) -> None:
        text = render_text(view_of(empty_data(loki_errors=fixture_20261208_logs())))
        assert "- mikrotik_exporter (unresolved): 7,510\n" in text
        assert "- onecli (unresolved): 2,495\n" in text
        assert "- slskd (unresolved): 382\n" in text
        assert "still happening" not in text.lower()
        assert "usual level" not in text
        assert "6-hour blocks" not in text  # no strip, so no key, in plain text

    def test_fallback_without_timelines(self) -> None:
        """Range query failed: counts and W2's bars, status "—", no strip, no key; the text has no status."""
        view = view_of(fixture_20261201())
        text, page = render_text(view), render_html(view)
        assert "- onecli: 1,115\n" in text
        errors = section(page, "Log errors <span", "Data storage</div>")
        assert errors.count(">—</td>") == 5
        assert "#d0d5dd" not in errors

    def test_board_counts_red_services(self) -> None:
        loki = fixture_20261208_logs()
        total = f"{loki['total_errors']:,}"
        # Red when any is red; the count is every unresolved one (4 red and slskd at its usual level).
        assert board(view_of(empty_data(loki_errors=loki)))["Log errors"] == ("act", f"{total} · 5 unresolved")
        row = next(r for r in view_of(empty_data(loki_errors=loki)).board if r.label == "Log errors")
        assert row.parts[1] == Part("5 unresolved", "bad", bold=True)

    def test_board_green_when_nothing_is_red(self) -> None:
        loki = _loki(15, 30, {"a": 10, "b": 5}, {"a": 20, "b": 10})
        loki["timelines"] = {"a": _at(1, count=10), "b": _at(100, count=5)}
        loki["timeline_end"] = GENERATED_AT
        assert board(view_of(empty_data(loki_errors=loki)))["Log errors"] == (
            "none",
            "15 · 1 unresolved, at its usual level",
        )
        loki["timelines"] = {"a": _at(1, count=10), "b": _at(2, count=5)}
        assert (
            board(view_of(empty_data(loki_errors=loki)))["Log errors"][1] == "15 · 2 unresolved, at their usual level"
        )

    def test_board_green_when_all_resolved(self) -> None:
        loki = _loki(30, 20, {"journal-server": 30}, {"journal-server": 20})
        loki["timelines"] = {"journal-server": _hours(JOURNAL_SERVER, one_hour=True)}
        loki["timeline_end"] = GENERATED_AT
        assert board(view_of(empty_data(loki_errors=loki)))["Log errors"] == ("ok", "30 · all resolved")

    def test_board_counts_a_red_new_source_outside_the_top_five(self) -> None:
        """The board and the needs-you list agree: a new source ranked 6th that is still happening turns the row red."""
        current = {"a": 100, "b": 90, "c": 80, "d": 70, "e": 60, "f": 12}
        previous = {"a": 100, "b": 90, "c": 80, "d": 70, "e": 60}
        loki = _loki(sum(current.values()), sum(previous.values()), current, previous)
        loki["timelines"] = {name: _at(1, count=count) for name, count in current.items()}
        loki["timeline_end"] = GENERATED_AT
        view = view_of(empty_data(loki_errors=loki))
        assert board(view)["Log errors"] == ("act", "412 · 6 unresolved")
        assert [item.title for item in rule_based_needs_you(empty_data(loki_errors=loki))][:1] == [
            "f: 12 errors, still happening (new)."
        ]

    def test_board_falls_back_to_w2_without_timelines(self) -> None:
        assert board(view_of(fixture_20261201()))["Log errors"] == ("act", "3,999 · down 53% · 2 new sources")


class TestNeedsYouOnlyRed:
    def test_rules_take_red_services_only(self) -> None:
        items = rule_based_needs_you(empty_data(loki_errors=fixture_20261208_logs()))
        assert [i.title for i in items] == [
            "mikrotik_exporter: 7,510 errors, still happening (new).",
            "sre-demo-loki: 3,439 errors, still happening (new).",
            "onecli: 2,495 errors, still happening (up 131%).",
        ]
        assert "failed to query wifi" in items[0].action

    def test_a_new_source_that_stopped_is_not_an_item(self) -> None:
        loki = _loki(130, 0, {"journal-server": 130}, {})
        loki["timelines"] = {"journal-server": _hours(JOURNAL_SERVER, one_hour=True)}
        loki["timeline_end"] = GENERATED_AT
        assert rule_based_needs_you(empty_data(loki_errors=loki)) == []

    def test_without_timelines_new_sources_stay_candidates(self) -> None:
        loki = _loki(130, 0, {"journal-server": 130}, {})
        items = rule_based_needs_you(empty_data(loki_errors=loki))
        assert [i.title for i in items] == ["journal-server: 130 errors, new this week."]

    def test_llm_input_marks_each_status(self) -> None:
        log = _needs_you_input(empty_data(loki_errors=fixture_20261208_logs()))["log_errors"]
        assert isinstance(log, dict)
        top = {entry["service"]: entry.get("status") for entry in log["top_services"]}
        assert top["mikrotik_exporter"] == "red: still happening (new)"
        assert top["onecli"] == "red: still happening (up 131%)"
        assert top["slskd"] == "grey: still happening (usual level)"
        assert top["journal-server"] == "green: stopped"
        assert "status" not in next(e for e in log["top_services"] if e["service"] == "library-worker")
        # A new source that has stopped is not offered as new.
        assert log["new_sources"] == ["mikrotik_exporter", "sre-demo-loki"]

    def test_prompt_says_only_red_services(self) -> None:
        from src.report.generator import _NEEDS_YOU_PROMPT

        assert 'status starts with "red"' in _NEEDS_YOU_PROMPT
        assert "stopped" in _NEEDS_YOU_PROMPT


class TestEmailSize:
    def test_full_report_with_five_strips_stays_far_below_gmails_clip(self) -> None:
        """Gmail clips messages above 102 KB; the full report with five strips stays below 60 KB."""
        data = fixture_20261201()
        data["loki_errors"] = fixture_20261208_logs()
        page = render_html(view_of(data, traffic=_traffic()))
        assert page.count("border-left:1px solid #98a2b3;") == 5
        assert len(page.encode()) < 60_000


class TestErrorsFitAPhone:
    """With strips, each service takes two lines (name and count; strip and status), so it fits a phone."""

    def test_strip_rows_have_no_fixed_columns_wider_than_a_phone(self) -> None:
        page = render_html(view_of(empty_data(loki_errors=fixture_20261208_logs())))
        errors = section(page, "Log errors <span", "Data storage</div>")
        widths = [int(w) for w in re.findall(r"(?<![-\w])width:(\d+)px", errors)]
        # 28 strip cells of 7 px plus the count column must fit in about 330 px of content.
        assert max((w for w in widths if w != 7), default=0) <= 80
        assert 28 * 7 + 80 <= 330
        assert errors.count("display:inline-table") == 5

    def test_status_beside_the_name_and_count_after_the_strip(self) -> None:
        page = render_html(view_of(empty_data(loki_errors=fixture_20261208_logs())))
        errors = section(page, "Log errors <span", "Data storage</div>")
        # John, 2026-12-08: the status beside the service's name, the count right after the strip.
        assert re.search(
            r'>mikrotik_exporter <span style="font-size:13px;"><span[^>]*>Unresolved</span></span>', errors
        )
        assert re.search(r'</tr></table><span style="white-space:nowrap;">7,510</span>', errors)
        assert "text-align:right" not in errors
