"""Tests for the Upgrade Advisor email (one short card per app) and the scheduler hook."""

import html
import re
from datetime import UTC, datetime
from typing import Any

import pytest

import src.report.scheduler as sched_mod
from src.provenance import sent_by
from src.upgrades.email import (
    AFTER_APPROVAL,
    RESULTS_HEADING,
    advisor_sent_by,
    label_links,
    render,
    render_abort,
)
from src.upgrades.job import ItemResult, RunSummary
from src.upgrades.models import DeployRecord
from src.upgrades.review import Review
from tests.upgrades_fixtures import TRAEFIK_261128

NOW = datetime(2026, 10, 26, 6, 0, tzinfo=UTC)
APPROVE_URL = "https://example.com/upgrades/batches/b1#token=T%2Bx"
ADVISORIES = "https://github.com/traefik/traefik/security/advisories"


def _deploy(did: int, outcome: str, detail: str) -> DeployRecord:
    return DeployRecord.model_validate(
        {"id": did, "verdict_id": did, "started_at": NOW, "outcome": outcome, "running_digest": None, "detail": detail}
    )


def _traefik() -> ItemResult:
    review = Review.model_validate(TRAEFIK_261128)
    return ItemResult(
        container="traefik",
        verdict="needs_you",
        review=review,
        running_version="v3.7.19",
        candidate_version="v3.8.0",
        security=True,
    )


def _upgrade(name: str = "alpha", summary: str = "Safe <b>bump</b>.") -> ItemResult:
    return ItemResult(
        container=name,
        verdict="upgrade",
        review=Review(verdict="upgrade", summary=summary, links=["https://github.com/o/alpha/releases/tag/v2.0.1"]),
        running_version="v2.0.0",
        candidate_version="v2.0.1",
    )


def _summary(kind: str = "digest") -> RunSummary:
    return RunSummary(
        email_kind=kind,  # type: ignore[arg-type]
        items=[
            _upgrade(),
            ItemResult(container="beta", verdict="needs_you", review=Review(verdict="needs_you", summary="Major.")),
            ItemResult(container="gamma", verdict="hold", hold_reason="unreleased build", hold_kind="unreleased"),
            ItemResult(container="delta", error="WudError"),
        ],
        approve_url=APPROVE_URL,
        outcomes=[_deploy(1, "ok", "digest matches; warning: loki skipped <x>"), _deploy(2, "failed", "readiness")],
        outcome_containers={1: "alpha", 2: "beta"},
    )


def _paragraphs(text: str) -> list[list[str]]:
    return [p.splitlines() for p in text.split("\n\n") if p.strip()]


def _after(text: str, heading: str) -> list[list[str]]:
    """The paragraphs (cards or lines) between ``heading`` and the next section heading."""
    paras = _paragraphs(text)
    start = next(i for i, p in enumerate(paras) if p == [heading]) + 1
    out: list[list[str]] = []
    for p in paras[start:]:
        if (len(p) == 1 and p[0].isupper()) or p[0] == "--":
            break
        out.append(p)
    return out


# --- the acceptance snapshot ---------------------------------------------------------------------------------------


def test_traefik_261128_renders_as_one_card_of_at_most_nine_lines(mock_settings: Any) -> None:
    summary = RunSummary(email_kind="digest", items=[_traefik()], approve_url=APPROVE_URL)
    _, text, _ = render(summary)
    cards = _after(text, "TO DECIDE")
    assert len(cards) == 1
    card = cards[0]
    assert card == [
        "traefik  v3.7.19 → v3.8.0  [Security fix]",
        "  v3.8.0 is a minor version bump that fixes 3 CVEs (also backported to v3.7.20) and includes many "
        "enhancements and bug fixes.",
        "  Risks:",
        "  - Minor version bump (3.7→3.8) with an explicit migration guide — potential breaking changes not fully "
        "visible from truncated release notes",
        "  - Known bug in v3.8.0: accesslog.fields.queryParameters.defaultMode=drop is ignored (issue #14393) — you "
        "have accessLog enabled",
        "  - v3.7.20 exists as a patch release with the same 3 CVE fixes but without the breaking-change risk; jumping "
        "straight to v3.8.0 skips the safer incremental path",
        "  +2 more on the review page",
        "  Release notes (v3.8.0) [1] · Release notes (v3.7.20) [2] · Migration guide [3] · 3 advisories [4] · "
        "Issue #14393 [5]",
    ]
    assert len(card) <= 9
    # the numbered links resolve at the end of the plain-text part
    assert "[1] https://github.com/traefik/traefik/releases/tag/v3.8.0" in text
    assert f"[4] {ADVISORIES}" in text
    assert "[5] https://github.com/traefik/traefik/issues/14393" in text
    assert "Change:" not in text  # the relevant changes live on the review page only


# --- subjects ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("items", "subject"),
    [
        (["upgrade", "needs_you"], "Upgrades this week: 1 to approve, 1 to decide"),
        (["upgrade", "upgrade"], "Upgrades this week: 2 to approve"),
        (["needs_you"], "Upgrades this week: 1 to decide"),
        (["error"], "Upgrades this week: 1 couldn't be reviewed"),
        (["upgrade", "error", "error"], "Upgrades this week: 1 to approve, 2 couldn't be reviewed"),
        (["hold"], "Upgrades this week: nothing to do"),
    ],
)
def test_digest_subject_counts_and_omits_zero_parts(mock_settings: Any, items: list[str], subject: str) -> None:
    built: list[ItemResult] = []
    for n, kind in enumerate(items):
        if kind == "error":
            built.append(ItemResult(container=f"c{n}", error="WudError"))
        else:
            built.append(ItemResult(container=f"c{n}", verdict=kind, review=Review(verdict=kind, summary="x")))  # type: ignore[arg-type]
    assert render(RunSummary(email_kind="digest", items=built))[0] == subject


def test_urgent_subject_names_the_container_and_version(mock_settings: Any) -> None:
    assert render(RunSummary(email_kind="urgent", items=[_traefik()]))[0] == (
        "Security fix: traefik v3.8.0 needs your decision"
    )
    item = _upgrade("traefik")
    item.security = True
    assert (
        render(RunSummary(email_kind="urgent", items=[item]))[0] == "Security fix: traefik v2.0.1 is ready to approve"
    )
    item.candidate_version = None
    assert render(RunSummary(email_kind="urgent", items=[item]))[0] == "Security fix: traefik is ready to approve"


def test_urgent_subject_with_several_items(mock_settings: Any) -> None:
    summary = RunSummary(email_kind="urgent", items=[_traefik(), _upgrade()])
    assert render(summary)[0] == "Security fixes: 2 upgrades need you"


# --- structure -----------------------------------------------------------------------------------------------------

HEADINGS = ["To approve", "To decide", "Couldn't review", RESULTS_HEADING, "Waiting"]


def test_sections_come_in_order_in_both_parts(mock_settings: Any) -> None:
    _, text, html_body = render(_summary())
    text_at = [text.index(f"\n{h.upper()}\n") for h in HEADINGS]
    assert text_at == sorted(text_at)
    html_at = [html_body.index(f">{html.escape(h)}</h2>") for h in HEADINGS]
    assert html_at == sorted(html_at)
    assert RESULTS_HEADING == "Deployed since the last email"
    assert "last 24 hours" not in text


def test_empty_sections_are_left_out(mock_settings: Any) -> None:
    _, text, html_body = render(RunSummary(email_kind="digest", items=[_upgrade()]))
    assert "TO APPROVE" in text
    for heading in HEADINGS[1:]:
        assert heading.upper() not in text
        assert f">{html.escape(heading)}</h2>" not in html_body


def test_top_has_one_approve_link_then_what_happens_after(mock_settings: Any) -> None:
    _, text, html_body = render(_summary())
    lines = text.splitlines()
    at = lines.index(f"Review and approve: {APPROVE_URL}")
    assert lines[at + 1 : at + 4] == list(AFTER_APPROVAL)
    assert html_body.count("Review and approve</a>") == 1
    assert f'href="{html.escape(APPROVE_URL, quote=True)}"' in html_body
    for line in AFTER_APPROVAL:
        assert html.escape(line) in html_body
    assert html_body.index("Review and approve</a>") < html_body.index(">To approve</h2>")


def test_no_approve_link_and_no_after_approval_lines_without_a_batch(mock_settings: Any) -> None:
    summary = _summary()
    summary.approve_url = None
    _, text, html_body = render(summary)
    assert "Review and approve" not in text and "Review and approve" not in html_body
    assert AFTER_APPROVAL[0] not in text


def test_security_items_carry_a_tag(mock_settings: Any) -> None:
    _, text, html_body = render(RunSummary(email_kind="digest", items=[_traefik(), _upgrade()]))
    assert text.count("[Security fix]") == 1
    assert html_body.count(">Security fix</span>") == 1


def test_missing_versions_read_unknown(mock_settings: Any) -> None:
    item = _upgrade()
    item.running_version = None
    _, text, _ = render(RunSummary(email_kind="digest", items=[item]))
    assert "alpha  unknown → v2.0.1" in text


# --- card text -----------------------------------------------------------------------------------------------------


def test_summary_is_cut_to_its_first_sentence(mock_settings: Any) -> None:
    _, text, _ = render(RunSummary(email_kind="digest", items=[_upgrade(summary="Fixes v1.2.3 crash. Also more.")]))
    assert "  Fixes v1.2.3 crash.\n" in text
    assert "Also more" not in text


def test_a_long_first_sentence_is_cut_to_200_characters(mock_settings: Any) -> None:
    long = "word " * 80 + "end."
    _, text, _ = render(RunSummary(email_kind="digest", items=[_upgrade(summary=long)]))
    line = _after(text, "TO APPROVE")[0][1].strip()
    assert line.endswith("…")
    assert len(line) <= 200


@pytest.mark.parametrize(("count", "more"), [(2, None), (3, None), (4, "+1 more on the review page"), (7, "+4 more")])
def test_at_most_three_risks(mock_settings: Any, count: int, more: str | None) -> None:
    item = _upgrade()
    assert item.review is not None
    item.review.risks = [f"Risk number {n}" for n in range(count)]
    _, text, html_body = render(RunSummary(email_kind="digest", items=[item]))
    shown = [line for line in text.splitlines() if line.startswith("  - Risk number")]
    assert len(shown) == min(count, 3)
    if more is None:
        assert "more on the review page" not in text
    else:
        assert more in text
        assert more in html_body


def test_no_risks_means_no_risks_heading(mock_settings: Any) -> None:
    _, text, _ = render(RunSummary(email_kind="digest", items=[_upgrade()]))
    assert "Risks:" not in text


# --- links ---------------------------------------------------------------------------------------------------------


def test_links_are_labelled_from_their_url() -> None:
    labelled = label_links(
        [
            "https://github.com/o/r/releases/tag/v1.2.0",
            "https://doc.example.io/v1/migrate/v1/#v120",
            "https://github.com/o/r/issues/42",
            "https://www.example.org/blog/post",
        ]
    )
    assert labelled == [
        ("Release notes", "https://github.com/o/r/releases/tag/v1.2.0"),
        ("Migration guide", "https://doc.example.io/v1/migrate/v1/#v120"),
        ("Issue #42", "https://github.com/o/r/issues/42"),
        ("example.org", "https://www.example.org/blog/post"),
    ]


def test_several_release_links_name_their_tag_and_advisories_fold() -> None:
    review = Review.model_validate(TRAEFIK_261128)
    assert label_links(review.links) == [
        ("Release notes (v3.8.0)", "https://github.com/traefik/traefik/releases/tag/v3.8.0"),
        ("Release notes (v3.7.20)", "https://github.com/traefik/traefik/releases/tag/v3.7.20"),
        ("Migration guide", "https://doc.traefik.io/traefik/v3.8/migrate/v3/#v380"),
        ("3 advisories", ADVISORIES),
        ("Issue #14393", "https://github.com/traefik/traefik/issues/14393"),
    ]


def test_one_advisory_links_to_itself() -> None:
    url = "https://github.com/o/r/security/advisories/GHSA-aaaa-bbbb-cccc"
    assert label_links([url]) == [("1 advisory", url)]


def test_at_most_five_links_and_only_web_links() -> None:
    urls = [f"https://h{n}.example.com/x" for n in range(8)]
    labelled = label_links(["javascript:alert(1)", "not a url", *urls])
    assert [u for _, u in labelled] == urls[:5]


def test_links_are_anchors_in_html(mock_settings: Any) -> None:
    _, _, html_body = render(RunSummary(email_kind="digest", items=[_traefik()]))
    assert f'<a href="{ADVISORIES}"' in html_body
    assert ">3 advisories</a>" in html_body
    assert "javascript:" not in html_body


# --- waiting -------------------------------------------------------------------------------------------------------


def test_waiting_is_one_readable_line_per_app(mock_settings: Any) -> None:
    mock_settings.user_timezone = "Europe/Amsterdam"
    eligible = datetime(2026, 11, 30, 23, 30, tzinfo=UTC)  # Tue 1 Dec 00:30 in Amsterdam, still Mon 30 Nov in UTC
    summary = RunSummary(
        email_kind="digest",
        items=[
            _upgrade(),
            ItemResult(
                container="loki", verdict="hold", hold_reason="too new", hold_kind="too_new", eligible_at=eligible
            ),
            ItemResult(container="open-webui", verdict="hold", hold_reason="unreleased build", hold_kind="unreleased"),
            ItemResult(container="tagged", verdict="hold", hold_reason="tag change", hold_kind="tag_change"),
            ItemResult(
                container="model",
                verdict="hold",
                hold_reason="A regression was reported. Wait for the patch.",
                hold_kind="model",
            ),
        ],
    )
    _, text, html_body = render(summary)
    assert _after(text, "WAITING") == [
        [
            "loki        too new, eligible Tue 1 Dec",
            "open-webui  no release yet",
            "tagged      tag change, digest-only policy",
            "model       A regression was reported.",
        ]
    ]
    assert "too new, eligible Tue 1 Dec" in html_body
    assert not re.search(r"\d{4}-\d{2}-\d{2}T", text + html_body)  # never a raw ISO timestamp


def test_waiting_date_uses_the_users_timezone(mock_settings: Any) -> None:
    mock_settings.user_timezone = "UTC"
    eligible = datetime(2026, 11, 30, 23, 30, tzinfo=UTC)
    item = ItemResult(container="loki", verdict="hold", hold_kind="too_new", eligible_at=eligible)
    _, text, _ = render(RunSummary(email_kind="digest", items=[_upgrade(), item]))
    assert "loki  too new, eligible Mon 30 Nov" in text


# --- escaping and deploy results (kept from the old renderer) ------------------------------------------------------


def test_email_escapes_html_and_flags_warnings(mock_settings: Any) -> None:
    _, text, html_body = render(_summary())
    assert "<b>bump</b>" not in html_body
    assert "&lt;b&gt;bump&lt;/b&gt;" in html_body
    assert "&lt;x&gt;" in html_body
    assert "alpha  upgraded, verified with warnings" in text
    assert "  Warning: loki skipped <x>" in text
    assert "beta   upgrade failed" in text
    assert "  readiness" in text


def test_every_model_value_is_escaped(mock_settings: Any) -> None:
    evil = '<script>alert("x")</script>'
    item = ItemResult(
        container="c<i>",
        verdict="needs_you",
        review=Review(verdict="needs_you", summary=evil, risks=[evil], links=[f"https://h.example.com/{evil}"]),
        running_version=evil,
        candidate_version=evil,
    )
    hold = ItemResult(container="h<i>", verdict="hold", hold_reason=evil, hold_kind="model")
    error = ItemResult(container="e<i>", error=evil)
    _, _, html_body = render(RunSummary(email_kind="digest", items=[item, hold, error]))
    assert "<script>" not in html_body
    assert "<i>" not in html_body


@pytest.mark.parametrize(
    ("outcome", "text"),
    [
        ("ok", "upgraded and verified"),
        ("digest_mismatch", "running a different version than approved"),
        ("skipped", "skipped, not deployed"),
        ("pending_verify", "deployed, checks not run yet"),
        ("triggering", "deploy still in progress"),
    ],
)
def test_deploy_outcomes_are_shown_in_plain_words(mock_settings: Any, outcome: str, text: str) -> None:
    summary = RunSummary(
        email_kind="digest", items=[], outcomes=[_deploy(1, outcome, "")], outcome_containers={1: "alpha"}
    )
    _, body, _ = render(summary)
    assert f"alpha  {text}" in body


# --- who sent it ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["digest", "urgent"])
def test_digest_and_urgent_emails_say_what_sent_them(mock_settings: Any, kind: str) -> None:
    summary = RunSummary(email_kind=kind, items=[_traefik()])  # type: ignore[arg-type]
    _, text, html_body = render(summary)
    line = sent_by(
        "Upgrade Advisor", "Weekly digest on Mondays; security fixes and failed deploys are emailed at once."
    )
    assert advisor_sent_by() == line
    assert text.rstrip().endswith(line)
    assert html.escape(line) in html_body


def test_the_footer_names_the_configured_digest_day(mock_settings: Any) -> None:
    mock_settings.upgrade_advisor_digest_weekday = "thu"
    assert "Weekly digest on Thursdays;" in advisor_sent_by()
    _, text, _ = render(_summary())
    assert "Weekly digest on Thursdays;" in text


def test_abort_email_names_only_the_exception_class_and_its_sender(mock_settings: Any) -> None:
    subject, text, html_body = render_abort("ValidationError")
    assert subject == "Upgrade advisor could not run: ValidationError"
    assert "ValidationError" in text
    assert "ValidationError" in html_body
    assert text.rstrip().endswith(advisor_sent_by())
    assert html.escape(advisor_sent_by()) in html_body


# --- scheduler -----------------------------------------------------------------------------------------------------


async def test_scheduler_registers_advisor_job_only_when_configured(mock_settings: Any) -> None:
    mock_settings.report_schedule_cron = ""
    mock_settings.upgrade_advisor_cron = "0 6 * * *"
    sched_mod.stop_scheduler()
    sched_mod.start_scheduler()
    assert sched_mod._scheduler is None  # cron set but advisor not configured

    mock_settings.upgrade_advisor_config_path = "/etc/allow.yml"
    mock_settings.upgrade_advisor_db_path = "/data/advisor.db"
    mock_settings.upgrade_advisor_wud_username = "u"
    mock_settings.upgrade_advisor_wud_password = "p"
    mock_settings.upgrade_advisor_public_base_url = "https://example.com"
    sched_mod.start_scheduler()
    try:
        assert sched_mod._scheduler is not None
        assert sched_mod._scheduler.get_job("upgrade_advisor") is not None
        assert sched_mod._scheduler.get_job("weekly_report") is None
    finally:
        sched_mod.stop_scheduler()

    mock_settings.upgrade_advisor_cron = ""
    mock_settings.report_schedule_cron = "0 8 * * 1"
    sched_mod.start_scheduler()
    try:
        assert sched_mod._scheduler is not None
        assert sched_mod._scheduler.get_job("upgrade_advisor") is None
        assert sched_mod._scheduler.get_job("weekly_report") is not None
    finally:
        sched_mod.stop_scheduler()


def _configure_advisor(mock_settings: Any, db_path: str) -> None:
    mock_settings.upgrade_advisor_config_path = "/etc/allow.yml"
    mock_settings.upgrade_advisor_db_path = db_path
    mock_settings.upgrade_advisor_wud_username = "u"
    mock_settings.upgrade_advisor_wud_password = "p"
    mock_settings.upgrade_advisor_public_base_url = "https://example.com"


async def test_start_scheduler_seeds_last_success_from_the_store(mock_settings: Any, tmp_path: Any) -> None:
    from datetime import UTC, datetime

    from prometheus_client import REGISTRY

    from src.observability.metrics import UPGRADE_LAST_SUCCESS
    from src.upgrades import store

    db = str(tmp_path / "advisor.db")
    conn = store.connect(db)
    store.set_last_success(conn, datetime(2026, 10, 25, 7, 0, tzinfo=UTC))
    conn.close()
    UPGRADE_LAST_SUCCESS.set(0)
    mock_settings.report_schedule_cron = ""
    mock_settings.upgrade_advisor_cron = ""  # seeding does not depend on the schedule
    sched_mod.start_scheduler()  # not configured: nothing seeded
    assert REGISTRY.get_sample_value("sre_assistant_upgrade_last_success_timestamp") == 0
    _configure_advisor(mock_settings, db)
    sched_mod.start_scheduler()
    expected = datetime(2026, 10, 25, 7, 0, tzinfo=UTC).timestamp()
    assert REGISTRY.get_sample_value("sre_assistant_upgrade_last_success_timestamp") == expected


async def test_seeding_failure_is_logged_not_raised(
    mock_settings: Any, tmp_path: Any, caplog: pytest.LogCaptureFixture
) -> None:
    mock_settings.report_schedule_cron = ""
    mock_settings.upgrade_advisor_cron = ""
    _configure_advisor(mock_settings, str(tmp_path / "missing-dir" / "advisor.db"))
    sched_mod.start_scheduler()
    assert any(r.levelname == "ERROR" and "last successful run" in r.getMessage() for r in caplog.records)


async def test_scheduled_advisor_job_swallows_and_counts_errors() -> None:
    from unittest.mock import AsyncMock, patch

    from prometheus_client import REGISTRY

    labels = {"status": "error"}
    before = REGISTRY.get_sample_value("sre_assistant_upgrade_runs_total", labels) or 0.0
    with patch("src.upgrades.job.run_advisor", AsyncMock(side_effect=RuntimeError("boom"))):
        await sched_mod._scheduled_advisor_job()  # must not raise
    assert REGISTRY.get_sample_value("sre_assistant_upgrade_runs_total", labels) == before + 1


def test_public_base_url_must_be_https() -> None:
    import pytest
    from pydantic import ValidationError

    from src.config import Settings

    base = {
        "openai_api_key": "k",
        "user_timezone": "UTC",
        "prometheus_url": "http://prom.test",
        "grafana_url": "http://grafana.test",
        "grafana_service_account_token": "t",
    }
    with pytest.raises(ValidationError, match="must start with https://"):
        Settings(_env_file=None, upgrade_advisor_public_base_url="http://example.com", **base)  # type: ignore[call-arg]
    ok = Settings(_env_file=None, upgrade_advisor_public_base_url="https://example.com", **base)  # type: ignore[call-arg]
    assert ok.upgrade_advisor_public_base_url == "https://example.com"
    empty = Settings(_env_file=None, upgrade_advisor_public_base_url="", **base)  # type: ignore[call-arg]
    assert empty.upgrade_advisor_public_base_url == ""


async def test_scheduled_advisor_job_counts_an_import_error() -> None:
    import sys
    from unittest.mock import patch

    from prometheus_client import REGISTRY

    labels = {"status": "error"}
    before = REGISTRY.get_sample_value("sre_assistant_upgrade_runs_total", labels) or 0.0
    with patch.dict(sys.modules, {"src.upgrades.job": None}):  # makes `import src.upgrades.job` raise ImportError
        await sched_mod._scheduled_advisor_job()  # must not raise
    assert REGISTRY.get_sample_value("sre_assistant_upgrade_runs_total", labels) == before + 1
