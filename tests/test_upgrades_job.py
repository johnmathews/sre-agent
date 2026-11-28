"""Tests for the daily Upgrade Advisor job (wud, releases and review patched at module level)."""

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from prometheus_client import REGISTRY

from src.upgrades import store
from src.upgrades.job import run_advisor
from src.upgrades.registry import RegistryError
from src.upgrades.releases import Release, ReleaseLookupError
from src.upgrades.review import Review
from src.upgrades.wud import WudContainer, WudError

NOW = datetime(2026, 10, 26, 6, 0, tzinfo=UTC)
OLD = "sha256:" + "a" * 64
NEW = "sha256:" + "b" * 64


def _allow(names: list[str]) -> str:
    entries = "".join(
        f"""  - name: {n}
    host: h{n}
    wud_url: http://10.0.0.15:3010
    registry: registry-1.docker.io
    repository: org/{n}
    tag: v1
    github_repo: org/{n}
    readiness_url: http://10.0.0.15:9090/ready
    pbs_guest: CT 901
    context_files: []
"""
        for n in names
    )
    return "containers:\n" + entries


def _release(tag: str, version: tuple[int, ...], age_days: int) -> Release:
    return Release(
        tag=tag, version=version, published_at=NOW - timedelta(days=age_days), body="", url="https://example.com"
    )


def _wud(kind: str | None = "digest", available: bool = True, cand: str = NEW) -> WudContainer:  # noqa: FBT001, FBT002
    return WudContainer(
        id="abcdef123456",
        name="x",
        running_digest=OLD,
        candidate_digest=cand,
        update_available=available,
        update_kind=kind,
    )


def _metric(name: str, labels: dict[str, str] | None = None) -> float:
    return REGISTRY.get_sample_value(name, labels or {}) or 0.0


@pytest.fixture
def env(mock_settings: Any, tmp_path: Path) -> Any:
    allow = tmp_path / "allow.yml"
    allow.write_text(_allow(["alpha"]))
    mock_settings.upgrade_advisor_config_path = str(allow)
    mock_settings.upgrade_advisor_db_path = str(tmp_path / "advisor.db")
    mock_settings.upgrade_advisor_public_base_url = "https://advisor.example.com/"
    mock_settings.upgrade_advisor_min_age_hours = 72
    mock_settings.upgrade_advisor_wud_username = "u"
    mock_settings.upgrade_advisor_wud_password = "p"
    return mock_settings


@pytest.fixture
def mocks() -> Iterator[dict[str, MagicMock]]:
    rel_old, rel_new = _release("v1.0.0", (1, 0, 0), 30), _release("v1.1.0", (1, 1, 0), 10)

    async def for_digest(c: Any, digest: str, rels: list[Release]) -> Release:
        return rel_new if digest == NEW else rel_old

    with (
        patch("src.upgrades.job.wud.get_container", AsyncMock(return_value=_wud())) as get,
        patch("src.upgrades.job.releases.list_releases", AsyncMock(return_value=[rel_new, rel_old])) as lst,
        patch("src.upgrades.job.releases.release_for_digest", AsyncMock(side_effect=for_digest)),
        patch("src.upgrades.job.releases.regression_issues", AsyncMock(return_value=[])),
        patch(
            "src.upgrades.job.review.review",
            AsyncMock(return_value=Review(verdict="upgrade", summary="fine")),
        ) as rev,
        patch("src.upgrades.job.verify.verify_pending", AsyncMock(return_value=[])),
        patch("src.upgrades.job.is_email_configured", return_value=True),
        patch("src.upgrades.job.send_report_email", return_value=True) as send,
    ):
        yield {"get": get, "list": lst, "review": rev, "send": send}


async def test_nothing_pending_sends_no_email_but_sets_last_success(env: Any, mocks: dict[str, MagicMock]) -> None:
    mocks["get"].return_value = _wud(available=False)
    before = _metric("sre_assistant_upgrade_runs_total", {"status": "success"})
    summary = await run_advisor(now=NOW)
    assert summary.items == []
    mocks["send"].assert_not_called()
    mocks["review"].assert_not_called()
    assert _metric("sre_assistant_upgrade_runs_total", {"status": "success"}) == before + 1
    assert _metric("sre_assistant_upgrade_last_success_timestamp") > 0


async def test_one_wud_host_down_reports_error_and_reviews_the_other(env: Any, mocks: dict[str, MagicMock]) -> None:
    Path(env.upgrade_advisor_config_path).write_text(_allow(["alpha", "beta"]))
    mocks["get"].side_effect = [WudError("WUD returned HTTP 503 listing containers\x00"), _wud()]
    # beta is old enough (first seen long ago)
    conn = store.connect(env.upgrade_advisor_db_path)
    store.first_seen(conn, "beta", NEW, NOW - timedelta(days=5))
    conn.close()
    summary = await run_advisor(now=NOW)
    by = {i.container: i for i in summary.items}
    assert by["alpha"].error == "WudError: WUD returned HTTP 503 listing containers "  # cleaned own message
    assert by["beta"].verdict == "upgrade"
    assert mocks["send"].call_args.args[2] == "Upgrades this week: 1 to approve, 1 couldn't be reviewed"


async def test_batch_contains_upgrade_and_needs_you_but_not_hold(env: Any, mocks: dict[str, MagicMock]) -> None:
    Path(env.upgrade_advisor_config_path).write_text(_allow(["alpha", "beta", "gamma"]))
    mocks["get"].side_effect = [_wud(), _wud(), _wud(kind="tag")]
    mocks["review"].side_effect = [Review(verdict="upgrade", summary="a"), Review(verdict="needs_you", summary="b")]
    conn = store.connect(env.upgrade_advisor_db_path)
    for n in ("alpha", "beta"):
        store.first_seen(conn, n, NEW, NOW - timedelta(days=5))
    conn.close()
    summary = await run_advisor(now=NOW)
    assert summary.batch_id is not None
    by = {i.container: i for i in summary.items}
    assert by["gamma"].verdict == "hold"
    assert by["gamma"].hold_reason == "tag change offered by WUD; digest-only policy"
    conn = store.connect(env.upgrade_advisor_db_path)
    members = {v.container for v in store.get_batch_verdicts(conn, summary.batch_id)}
    conn.close()
    assert members == {"alpha", "beta"}
    assert mocks["review"].await_count == 2  # the tag-change hold was never reviewed


async def test_approve_url_uses_public_base_and_token(env: Any, mocks: dict[str, MagicMock]) -> None:
    conn = store.connect(env.upgrade_advisor_db_path)
    store.first_seen(conn, "alpha", NEW, NOW - timedelta(days=5))
    conn.close()
    summary = await run_advisor(now=NOW)
    assert summary.approve_url is not None
    parts = urlsplit(summary.approve_url)
    assert f"{parts.scheme}://{parts.netloc}" == "https://advisor.example.com"
    assert parts.path == f"/upgrades/batches/{summary.batch_id}"
    assert parts.query == ""  # the token is in the fragment, which browsers never send
    assert parts.fragment.startswith("token=")
    token = parse_qs(parts.fragment)["token"][0]
    conn = store.connect(env.upgrade_advisor_db_path)
    assert summary.batch_id is not None
    assert store.check_batch(conn, summary.batch_id, token, NOW) == "ok"
    conn.close()
    markdown, html_body, _ = mocks["send"].call_args.args
    assert summary.approve_url in markdown
    for body in (markdown, html_body):
        assert "#token=" in body and "?token=" not in body and "&token=" not in body


async def test_too_new_candidate_is_held_before_review(env: Any, mocks: dict[str, MagicMock]) -> None:
    summary = await run_advisor(now=NOW)  # first seen now -> too new
    assert summary.items[0].verdict == "hold"
    assert "too new" in (summary.items[0].hold_reason or "")
    mocks["review"].assert_not_called()
    assert summary.batch_id is None
    assert summary.email_kind == "none"
    mocks["send"].assert_not_called()  # a Monday with only held items sends nothing (it used to send daily)


async def test_dry_run_sends_nothing_and_creates_no_batch(env: Any, mocks: dict[str, MagicMock]) -> None:
    conn = store.connect(env.upgrade_advisor_db_path)
    store.first_seen(conn, "alpha", NEW, NOW - timedelta(days=5))
    conn.close()
    summary = await run_advisor(now=NOW, send_email=False)
    assert summary.items[0].verdict == "upgrade"
    assert summary.items[0].verdict_id is None
    assert summary.batch_id is None
    assert summary.approve_url is None
    mocks["send"].assert_not_called()


async def test_dry_run_saves_no_verdicts_but_records_first_seen(env: Any, mocks: dict[str, MagicMock]) -> None:
    conn = store.connect(env.upgrade_advisor_db_path)
    before = conn.execute("SELECT * FROM verdicts").fetchall()
    conn.close()
    summary = await run_advisor(now=NOW, send_email=False)  # alpha is too new: a hold, which is not saved either
    assert summary.items and all(i.verdict_id is None for i in summary.items)
    conn = store.connect(env.upgrade_advisor_db_path)
    try:
        assert conn.execute("SELECT * FROM verdicts").fetchall() == before == []
        assert store.first_seen(conn, "alpha", NEW, NOW + timedelta(days=9)) == NOW
    finally:
        conn.close()


async def test_unloadable_allowlist_aborts_with_class_name_only(env: Any, mocks: dict[str, MagicMock]) -> None:
    Path(env.upgrade_advisor_config_path).write_text("containers: [")
    before = _metric("sre_assistant_upgrade_runs_total", {"status": "error"})
    summary = await run_advisor(now=NOW)
    assert summary.aborted is not None
    assert _metric("sre_assistant_upgrade_runs_total", {"status": "error"}) == before + 1
    subject = mocks["send"].call_args.args[2]
    assert subject == f"Upgrade advisor could not run: {summary.aborted}"
    mocks["get"].assert_not_called()


def _deploy_at(env: Any, at: datetime, container: str = "alpha") -> int:
    conn = store.connect(env.upgrade_advisor_db_path)
    try:
        vid = store.save_verdict(
            conn,
            container=container,
            running_digest=OLD,
            candidate_digest="sha256:" + "d" * 64,
            running_version=None,
            candidate_version=None,
            verdict="upgrade",
            summary="s",
            details={},
            now=at - timedelta(hours=1),
        )
        return store.save_deploy(
            conn,
            verdict_id=vid,
            now=at,
            outcome="ok",
            running_digest=NEW,
            detail="digest matches; warning: loki skipped",
        )
    finally:
        conn.close()


async def test_deploy_results_alone_send_no_email(env: Any, mocks: dict[str, MagicMock]) -> None:
    """Changed: deploy results used to trigger the daily email; now they wait for the next digest."""
    mocks["get"].return_value = _wud(available=False)
    _deploy_at(env, NOW - timedelta(hours=5))
    summary = await run_advisor(now=NOW)
    assert summary.outcome_containers  # still collected
    assert summary.email_kind == "none"
    mocks["send"].assert_not_called()


async def test_deploy_results_go_in_the_next_digest(env: Any, mocks: dict[str, MagicMock]) -> None:
    mocks["get"].return_value = _wud(available=False)
    _deploy_at(env, NOW + timedelta(days=1), container="beta")  # a Tuesday deploy
    await run_advisor(now=NOW + timedelta(days=1, hours=1))  # nothing to do: no email
    mocks["send"].assert_not_called()
    mocks["get"].return_value = _wud()
    conn = store.connect(env.upgrade_advisor_db_path)
    store.first_seen(conn, "alpha", NEW, NOW)
    conn.close()
    monday = await run_advisor(now=NOW + timedelta(days=7))
    assert monday.email_kind == "digest"
    body = mocks["send"].call_args.args[0]
    assert "beta  upgraded, verified with warnings" in body  # no email yet: the last 7 days are covered


async def test_deploy_results_cover_the_time_since_the_last_sent_email(env: Any, mocks: dict[str, MagicMock]) -> None:
    await _ready(env)
    before = _deploy_at(env, NOW - timedelta(hours=1), container="beta")
    first = await run_advisor(now=NOW)  # the Monday digest
    assert first.email_kind == "digest" and [d.id for d in first.outcomes] == [before]
    after = _deploy_at(env, NOW + timedelta(days=3), container="gamma")
    second = await run_advisor(now=NOW + timedelta(days=7))
    assert second.email_kind == "digest"
    assert [d.id for d in second.outcomes] == [after]  # only what happened since the last email


async def test_unreadable_allowlist_path_aborts_with_email(
    env: Any, mocks: dict[str, MagicMock], tmp_path: Path
) -> None:
    env.upgrade_advisor_config_path = str(tmp_path)  # a directory -> IsADirectoryError
    summary = await run_advisor(now=NOW)
    assert summary.aborted == "IsADirectoryError"
    assert mocks["send"].call_args.args[2] == "Upgrade advisor could not run: IsADirectoryError"


async def _ready(env: Any) -> None:
    conn = store.connect(env.upgrade_advisor_db_path)
    store.first_seen(conn, "alpha", NEW, NOW - timedelta(days=5))
    conn.close()


async def test_email_send_failure_counts_error_and_not_last_success(env: Any, mocks: dict[str, MagicMock]) -> None:
    await _ready(env)
    mocks["send"].return_value = False
    err = _metric("sre_assistant_upgrade_runs_total", {"status": "error"})
    ok = _metric("sre_assistant_upgrade_runs_total", {"status": "success"})
    last = _metric("sre_assistant_upgrade_last_success_timestamp")
    summary = await run_advisor(now=NOW)
    assert summary.aborted == "EmailNotSent"
    assert _metric("sre_assistant_upgrade_runs_total", {"status": "error"}) == err + 1
    assert _metric("sre_assistant_upgrade_runs_total", {"status": "success"}) == ok
    assert _metric("sre_assistant_upgrade_last_success_timestamp") == last


async def test_email_not_configured_counts_error(env: Any, mocks: dict[str, MagicMock]) -> None:
    await _ready(env)
    err = _metric("sre_assistant_upgrade_runs_total", {"status": "error"})
    last = _metric("sre_assistant_upgrade_last_success_timestamp")
    with patch("src.upgrades.job.is_email_configured", return_value=False):
        summary = await run_advisor(now=NOW)
    assert summary.aborted == "EmailNotSent"
    assert _metric("sre_assistant_upgrade_runs_total", {"status": "error"}) == err + 1
    assert _metric("sre_assistant_upgrade_last_success_timestamp") == last


async def test_verify_pending_failure_is_reported_in_the_email(env: Any, mocks: dict[str, MagicMock]) -> None:
    mocks["get"].return_value = _wud(available=False)
    with patch("src.upgrades.job.verify.verify_pending", AsyncMock(side_effect=RuntimeError("secret"))):
        summary = await run_advisor(now=NOW)
    assert [(i.container, i.error) for i in summary.items] == [("deploy verification", "RuntimeError")]
    body = mocks["send"].call_args.args[0]
    assert "deploy verification" in body
    assert "RuntimeError" in body
    assert "secret" not in body


async def test_model_hold_keeps_its_summary_as_reason(env: Any, mocks: dict[str, MagicMock]) -> None:
    await _ready(env)
    mocks["review"].return_value = Review(verdict="hold", summary="regression reported upstream")
    summary = await run_advisor(now=NOW)
    assert summary.items[0].verdict == "hold"
    assert summary.items[0].hold_reason == "regression reported upstream"
    assert summary.batch_id is None


async def test_update_without_digests_is_an_error_item(env: Any, mocks: dict[str, MagicMock]) -> None:
    mocks["get"].return_value = WudContainer(
        id="abcdef123456",
        name="alpha",
        running_digest=None,
        candidate_digest=None,
        update_available=True,
        update_kind="digest",
    )
    summary = await run_advisor(now=NOW)
    assert summary.items[0].error == "WUD reported an update without digests"
    mocks["review"].assert_not_called()


async def test_same_github_repo_lists_releases_once(env: Any, mocks: dict[str, MagicMock]) -> None:
    text = _allow(["alpha", "beta"]).replace("org/beta", "org/alpha")
    Path(env.upgrade_advisor_config_path).write_text(text)
    conn = store.connect(env.upgrade_advisor_db_path)
    for n in ("alpha", "beta"):
        store.first_seen(conn, n, NEW, NOW - timedelta(days=5))
    conn.close()
    await run_advisor(now=NOW)
    assert mocks["list"].await_count == 1


def _model_rows(env: Any) -> list[Any]:
    conn = store.connect(env.upgrade_advisor_db_path)
    try:
        return conn.execute("SELECT * FROM verdicts WHERE details != '{}' ORDER BY id").fetchall()
    finally:
        conn.close()


async def test_a_second_run_reuses_the_review_and_keeps_the_first_link(env: Any, mocks: dict[str, MagicMock]) -> None:
    await _ready(env)
    first = await run_advisor(now=NOW)
    second = await run_advisor(now=NOW + timedelta(days=1))
    assert mocks["review"].await_count == 1  # one model call for an unchanged candidate
    assert len(_model_rows(env)) == 1  # and one verdict row
    assert first.items[0].verdict_id == second.items[0].verdict_id is not None
    assert second.items[0].review == Review(verdict="upgrade", summary="fine")  # rebuilt from the stored review
    assert first.batch_id is not None and second.batch_id is None  # the item is already in the first link's batch
    conn = store.connect(env.upgrade_advisor_db_path)
    try:
        latest = store.latest_verdict_for_container(conn, "alpha")
        assert latest is not None and latest.id == first.items[0].verdict_id  # so the first link is not superseded
    finally:
        conn.close()


async def test_the_batch_link_lives_for_the_configured_eight_days(env: Any, mocks: dict[str, MagicMock]) -> None:
    await _ready(env)
    env.upgrade_advisor_batch_ttl_hours = 192
    summary = await run_advisor(now=NOW)
    assert summary.batch_id is not None
    conn = store.connect(env.upgrade_advisor_db_path)
    try:
        batch = store.get_batch(conn, summary.batch_id)
    finally:
        conn.close()
    assert batch is not None and batch.expires_at == NOW + timedelta(days=8)


async def test_a_review_seven_days_old_is_redone_and_refreshed_in_place_when_unchanged(
    env: Any, mocks: dict[str, MagicMock]
) -> None:
    await _ready(env)
    first = await run_advisor(now=NOW)  # the Monday digest: its link carries the verdict
    env.upgrade_advisor_digest_weekday = "fri"  # no digest on the later runs, so nothing is cloned
    await run_advisor(now=NOW + timedelta(days=6, hours=23))  # still fresh: reused
    assert mocks["review"].await_count == 1
    mocks["review"].return_value = Review(verdict="upgrade", summary="still fine")
    later = await run_advisor(now=NOW + timedelta(days=7))
    assert mocks["review"].await_count == 2
    [row] = _model_rows(env)  # same verdict: the row is refreshed, so the link that carries it stays valid
    assert row["id"] == first.items[0].verdict_id == later.items[0].verdict_id
    assert row["summary"] == "still fine"
    assert row["created_at"].startswith("2026-11-02T06:00")
    assert row["batch_id"] == first.batch_id


async def test_a_redone_review_with_a_new_verdict_is_a_new_row(env: Any, mocks: dict[str, MagicMock]) -> None:
    await _ready(env)
    first = await run_advisor(now=NOW)
    mocks["review"].return_value = Review(verdict="hold", summary="regression reported upstream")
    later = await run_advisor(now=NOW + timedelta(days=8))
    assert mocks["review"].await_count == 2
    assert later.items[0].verdict == "hold"
    assert later.items[0].verdict_id != first.items[0].verdict_id  # supersedes the older link, as it must
    assert len(_model_rows(env)) == 2


@pytest.mark.parametrize("change", ["candidate", "running"])
async def test_a_changed_digest_is_reviewed_again(env: Any, mocks: dict[str, MagicMock], change: str) -> None:
    await _ready(env)
    await run_advisor(now=NOW)
    newer = "sha256:" + "c" * 64
    moved = _wud(cand=newer) if change == "candidate" else _wud().model_copy(update={"running_digest": newer})
    mocks["get"].return_value = moved
    conn = store.connect(env.upgrade_advisor_db_path)
    store.first_seen(conn, "alpha", moved.candidate_digest or "", NOW - timedelta(days=5))
    conn.close()
    await run_advisor(now=NOW + timedelta(days=1))
    assert mocks["review"].await_count == 2


async def test_a_gate_hold_since_the_review_makes_the_next_run_review_again(
    env: Any, mocks: dict[str, MagicMock]
) -> None:
    await _ready(env)
    await run_advisor(now=NOW)
    with patch("src.upgrades.job.review.gate", return_value="unreleased build"):
        held = await run_advisor(now=NOW + timedelta(days=1))
    assert held.items[0].verdict == "hold"
    await run_advisor(now=NOW + timedelta(days=2))
    assert mocks["review"].await_count == 2  # the newest row was a gate hold, not a review to reuse


async def test_a_failed_review_is_never_reused(env: Any, mocks: dict[str, MagicMock]) -> None:
    await _ready(env)
    mocks["review"].return_value = Review(verdict="needs_you", summary="review failed: TimeoutError; see logs")
    await run_advisor(now=NOW)
    mocks["review"].return_value = Review(verdict="upgrade", summary="fine")
    second = await run_advisor(now=NOW + timedelta(days=1))
    assert mocks["review"].await_count == 2
    assert second.items[0].verdict == "upgrade"


async def test_a_review_is_not_reused_when_another_verdict_of_the_container_is_newer(
    env: Any, mocks: dict[str, MagicMock]
) -> None:
    await _ready(env)
    await run_advisor(now=NOW)
    conn = store.connect(env.upgrade_advisor_db_path)
    store.save_verdict(
        conn,
        container="alpha",
        running_digest=OLD,
        candidate_digest="sha256:" + "c" * 64,
        running_version=None,
        candidate_version=None,
        verdict="hold",
        summary="unreleased build",
        details={},
        now=NOW + timedelta(hours=12),
    )
    conn.close()
    second = await run_advisor(now=NOW + timedelta(days=1))
    assert mocks["review"].await_count == 2  # reusing the old row would leave the other row superseding it
    conn = store.connect(env.upgrade_advisor_db_path)
    try:
        latest = store.latest_verdict_for_container(conn, "alpha")
    finally:
        conn.close()
    assert latest is not None and latest.id == second.items[0].verdict_id


async def test_a_dry_run_reuses_a_stored_review_without_writing(env: Any, mocks: dict[str, MagicMock]) -> None:
    await _ready(env)
    first = await run_advisor(now=NOW)
    before = _model_rows(env)
    dry = await run_advisor(now=NOW + timedelta(days=1), send_email=False)
    assert mocks["review"].await_count == 1
    assert dry.items[0].verdict_id == first.items[0].verdict_id
    assert [tuple(r) for r in _model_rows(env)] == [tuple(r) for r in before]


def _stored_last_success(env: Any) -> datetime | None:
    conn = store.connect(env.upgrade_advisor_db_path)
    try:
        return store.get_last_success(conn)
    finally:
        conn.close()


async def test_successful_run_persists_last_success(env: Any, mocks: dict[str, MagicMock]) -> None:
    mocks["get"].return_value = _wud(available=False)
    before = datetime.now(UTC)
    await run_advisor(now=NOW)
    stored = _stored_last_success(env)
    assert stored is not None and stored >= before
    assert _metric("sre_assistant_upgrade_last_success_timestamp") == stored.timestamp()


async def test_dry_run_and_failed_runs_do_not_persist_last_success(env: Any, mocks: dict[str, MagicMock]) -> None:
    await _ready(env)
    await run_advisor(now=NOW, send_email=False)
    assert _stored_last_success(env) is None
    mocks["send"].return_value = False
    summary = await run_advisor(now=NOW)
    assert summary.aborted == "EmailNotSent"
    assert _stored_last_success(env) is None


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (RegistryError("no release of alpha matched sha256:bbbbbbbbbbbb"), "RegistryError: no release of alpha"),
        (ReleaseLookupError("GitHub returned HTTP 502 for releases of org/alpha"), "ReleaseLookupError: GitHub"),
        (RuntimeError("secret token sk-ant-xyz"), "RuntimeError"),
    ],
)
async def test_error_items_show_our_own_messages_only(
    env: Any, mocks: dict[str, MagicMock], exc: Exception, expected: str
) -> None:
    mocks["list"].side_effect = exc
    summary = await run_advisor(now=NOW)
    [item] = summary.items
    assert item.error is not None and item.error.startswith(expected)
    if isinstance(exc, RuntimeError):
        assert item.error == "RuntimeError"


async def test_a_failure_after_the_loop_aborts_with_an_email(
    env: Any, mocks: dict[str, MagicMock], tmp_path: Path
) -> None:
    env.upgrade_advisor_db_path = str(tmp_path / "missing-dir" / "advisor.db")  # cannot be created
    before = _metric("sre_assistant_upgrade_runs_total", {"status": "error"})
    summary = await run_advisor(now=NOW)
    assert summary.aborted == "OperationalError"
    assert _metric("sre_assistant_upgrade_runs_total", {"status": "error"}) == before + 1
    assert mocks["send"].call_args.args[2] == "Upgrade advisor could not run: OperationalError"


async def test_a_batch_failure_aborts_with_an_email(env: Any, mocks: dict[str, MagicMock]) -> None:
    await _ready(env)
    with patch("src.upgrades.job.store.create_batch", side_effect=ValueError("verdict 1 already in a batch")):
        summary = await run_advisor(now=NOW)
    assert summary.aborted == "ValueError"
    assert mocks["send"].call_args.args[2] == "Upgrade advisor could not run: ValueError"


# ---------------------------------------------------------------------------
# W3: when to email (a weekly digest when there is something to do; urgent for a new security fix)
# ---------------------------------------------------------------------------

TUE, WED, THU = NOW + timedelta(days=1), NOW + timedelta(days=2), NOW + timedelta(days=3)
NEXT_MON = NOW + timedelta(days=7)
TODAY_MON = NOW.date()


def _it(container: str, verdict: str | None = "upgrade", *, security: bool = False, error: str | None = None) -> Any:
    from src.upgrades.job import ItemResult

    return ItemResult(container=container, verdict=verdict, security=security, error=error)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("items", "day", "notified", "overdue", "expected"),
    [
        ([("loki", "hold", False, None)], 0, set(), False, "none"),  # held-only Monday
        ([("alpha", "upgrade", False, None)], 1, set(), False, "none"),  # Tuesday, not security
        ([("alpha", "upgrade", False, None)], 0, set(), False, "digest"),  # Monday
        ([("alpha", "needs_you", False, None)], 0, set(), False, "digest"),
        ([("traefik", "needs_you", True, None)], 2, set(), False, "urgent"),  # Wednesday, new security fix
        ([("traefik", "needs_you", True, None)], 3, {"traefik"}, False, "none"),  # Thursday: already emailed
        ([("traefik", "needs_you", True, None)], 0, {"traefik"}, False, "digest"),  # carried into Monday
        ([("traefik", "needs_you", True, None)], 0, set(), False, "digest"),  # both apply: one digest
        ([("traefik", "hold", True, None)], 2, set(), False, "none"),  # a held security review is not urgent
        ([("x", None, False, "WudError")], 0, set(), False, "digest"),  # could not review: something to do
        ([("x", None, False, "WudError")], 2, set(), False, "none"),
        ([("alpha", "upgrade", False, None)], 1, set(), True, "digest"),  # Monday's digest failed to send
        ([], 0, set(), True, "none"),
    ],
)
def test_plan_email(
    items: list[tuple[str, str | None, bool, str | None]],
    day: int,
    notified: set[str],
    overdue: bool,  # noqa: FBT001
    expected: str,
) -> None:
    from src.upgrades.job import RunSummary, plan_email

    summary = RunSummary(items=[_it(c, v, security=sec, error=err) for c, v, sec, err in items])
    today = TODAY_MON + timedelta(days=day)
    assert plan_email(summary, today, notified, digest_weekday=0, digest_overdue=overdue) == expected


def _verdict_row(env: Any, vid: int | None) -> Any:
    assert vid is not None
    conn = store.connect(env.upgrade_advisor_db_path)
    try:
        return store.get_verdict(conn, vid)
    finally:
        conn.close()


def _members(env: Any, batch_id: str | None) -> set[str]:
    assert batch_id is not None
    conn = store.connect(env.upgrade_advisor_db_path)
    try:
        return {v.container for v in store.get_batch_verdicts(conn, batch_id)}
    finally:
        conn.close()


async def test_an_actionable_item_on_a_tuesday_waits_for_monday(env: Any, mocks: dict[str, MagicMock]) -> None:
    await _ready(env)
    tuesday = await run_advisor(now=TUE)
    assert tuesday.email_kind == "none" and tuesday.batch_id is None
    mocks["send"].assert_not_called()
    assert _verdict_row(env, tuesday.items[0].verdict_id).notified_at is None
    monday = await run_advisor(now=NEXT_MON)
    assert monday.email_kind == "digest"
    assert monday.items[0].verdict_id == tuesday.items[0].verdict_id  # reused, not yet batched: no clone needed
    assert _members(env, monday.batch_id) == {"alpha"}
    assert _verdict_row(env, monday.items[0].verdict_id).notified_at == NEXT_MON
    assert mocks["review"].await_count == 1


async def test_a_security_fix_is_emailed_at_once_then_carried_into_monday(
    env: Any, mocks: dict[str, MagicMock]
) -> None:
    await _ready(env)
    mocks["review"].return_value = Review(verdict="needs_you", summary="fixes a CVE", security=True)
    wed = await run_advisor(now=WED)
    assert wed.email_kind == "urgent" and mocks["send"].call_count == 1
    assert wed.items[0].security is True
    original = wed.items[0].verdict_id
    assert _members(env, wed.batch_id) == {"alpha"}
    assert _verdict_row(env, original).notified_at == WED

    thu = await run_advisor(now=THU)
    assert thu.email_kind == "none" and mocks["send"].call_count == 1  # already emailed

    mon = await run_advisor(now=NEXT_MON)  # still undecided: in the digest with a fresh link
    assert mon.email_kind == "digest" and mocks["send"].call_count == 2
    clone = mon.items[0].verdict_id
    assert clone != original
    assert _members(env, mon.batch_id) == {"alpha"}
    assert mon.batch_id != wed.batch_id
    row = _verdict_row(env, clone)
    assert row.notified_at == NEXT_MON and row.batch_id == mon.batch_id
    assert mocks["review"].await_count == 1  # the clone is the same review


async def test_an_urgent_email_carries_only_the_new_security_items(env: Any, mocks: dict[str, MagicMock]) -> None:
    Path(env.upgrade_advisor_config_path).write_text(_allow(["alpha", "beta", "gamma"]))
    mocks["get"].side_effect = lambda c: _wud()
    conn = store.connect(env.upgrade_advisor_db_path)
    for n in ("alpha", "beta"):
        store.first_seen(conn, n, NEW, NOW - timedelta(days=5))
    conn.close()  # gamma is too new: held

    async def by_container(cand: Any) -> Review:
        sec = cand.container.name == "alpha"
        return Review(verdict="needs_you" if sec else "upgrade", summary=cand.container.name, security=sec)

    mocks["review"].side_effect = by_container
    wed = await run_advisor(now=WED)
    assert wed.email_kind == "urgent"
    assert [i.container for i in wed.items] == ["alpha"]  # the email shows what its link carries
    assert _members(env, wed.batch_id) == {"alpha"}
    mon = await run_advisor(now=NEXT_MON)
    assert mon.email_kind == "digest"
    assert {i.container for i in mon.items} == {"alpha", "beta", "gamma"}  # gamma's 72 h have passed since Wednesday
    assert _members(env, mon.batch_id) == {"alpha", "beta", "gamma"}


@pytest.mark.parametrize("security", [False, True])
async def test_a_declined_item_is_never_emailed_again(env: Any, mocks: dict[str, MagicMock], security: bool) -> None:  # noqa: FBT001
    await _ready(env)
    mocks["review"].return_value = Review(verdict="needs_you", summary="s", security=security)
    first = await run_advisor(now=NOW)
    assert first.email_kind == "digest"
    conn = store.connect(env.upgrade_advisor_db_path)
    assert first.items[0].verdict_id is not None
    store.record_decision(conn, first.items[0].verdict_id, False, NOW + timedelta(hours=1))  # noqa: FBT003
    conn.close()
    for day in (WED, NEXT_MON, NEXT_MON + timedelta(days=7, hours=1)):  # the last one is re-reviewed (> 7 days)
        later = await run_advisor(now=day)
        assert later.items == [] and later.email_kind == "none"
    assert mocks["send"].call_count == 1


async def test_a_failed_urgent_send_is_tried_again_the_next_run(env: Any, mocks: dict[str, MagicMock]) -> None:
    await _ready(env)
    mocks["review"].return_value = Review(verdict="upgrade", summary="s", security=True)
    mocks["send"].return_value = False
    wed = await run_advisor(now=WED)
    assert wed.email_kind == "urgent" and wed.aborted == "EmailNotSent"
    assert _verdict_row(env, wed.items[0].verdict_id).notified_at is None
    mocks["send"].return_value = True
    thu = await run_advisor(now=THU)
    assert thu.email_kind == "urgent" and thu.aborted is None
    assert _members(env, thu.batch_id) == {"alpha"}  # a fresh link: the failed email's batch was cloned out of
    assert _verdict_row(env, thu.items[0].verdict_id).notified_at == THU
    assert (await run_advisor(now=THU + timedelta(days=1))).email_kind == "none"


async def test_a_failed_digest_is_sent_the_next_day(env: Any, mocks: dict[str, MagicMock]) -> None:
    await _ready(env)
    mocks["send"].return_value = False
    assert (await run_advisor(now=NOW)).aborted == "EmailNotSent"
    mocks["send"].return_value = True
    tue = await run_advisor(now=TUE)
    assert tue.email_kind == "digest" and tue.aborted is None
    assert (await run_advisor(now=WED)).email_kind == "none"


async def test_a_dry_run_reports_the_kind_and_marks_nothing(env: Any, mocks: dict[str, MagicMock]) -> None:
    await _ready(env)
    mocks["review"].return_value = Review(verdict="upgrade", summary="s", security=True)
    dry = await run_advisor(now=WED, send_email=False)
    assert dry.email_kind == "urgent"
    assert dry.batch_id is None and dry.approve_url is None
    mocks["send"].assert_not_called()
    conn = store.connect(env.upgrade_advisor_db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM verdicts").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 0
        assert store.last_email_sent(conn) is None
    finally:
        conn.close()
    real = await run_advisor(now=WED)  # and the real run still sees the item as new
    assert real.email_kind == "urgent" and mocks["send"].call_count == 1


@pytest.mark.parametrize(("tz", "expected"), [("Europe/Amsterdam", "digest"), ("UTC", "none")])
async def test_the_digest_day_is_read_in_the_user_timezone(
    env: Any, mocks: dict[str, MagicMock], tz: str, expected: str
) -> None:
    await _ready(env)
    env.user_timezone = tz
    sunday_late_utc = datetime(2026, 10, 25, 23, 30, tzinfo=UTC)  # 00:30 on Monday in Amsterdam (CET)
    assert (await run_advisor(now=sunday_late_utc)).email_kind == expected


async def test_a_digest_on_another_weekday(env: Any, mocks: dict[str, MagicMock]) -> None:
    await _ready(env)
    env.upgrade_advisor_digest_weekday = "thu"
    assert (await run_advisor(now=NOW)).email_kind == "none"
    assert (await run_advisor(now=THU)).email_kind == "digest"


async def test_the_item_carries_versions_and_hold_details(env: Any, mocks: dict[str, MagicMock]) -> None:
    Path(env.upgrade_advisor_config_path).write_text(_allow(["alpha", "beta", "gamma", "delta"]))
    mocks["get"].side_effect = [_wud(), _wud(), _wud(kind="tag"), _wud()]
    mocks["review"].side_effect = [Review(verdict="upgrade", summary="a"), Review(verdict="hold", summary="bug")]
    conn = store.connect(env.upgrade_advisor_db_path)
    for n in ("alpha", "beta"):
        store.first_seen(conn, n, NEW, NOW - timedelta(days=5))
    conn.close()
    by = {i.container: i for i in (await run_advisor(now=NOW)).items}
    assert (by["alpha"].running_version, by["alpha"].candidate_version) == ("v1.0.0", "v1.1.0")
    assert (by["alpha"].hold_kind, by["alpha"].eligible_at, by["alpha"].security) == (None, None, False)
    assert by["beta"].hold_kind == "model"
    assert by["gamma"].hold_kind == "tag_change" and by["gamma"].candidate_version is None
    assert by["delta"].hold_kind == "too_new"
    assert by["delta"].eligible_at == NOW + timedelta(hours=72) - timedelta(hours=1)  # min age less the slack
    assert by["delta"].candidate_version == "v1.1.0"


async def test_an_unreleased_build_is_its_own_hold_kind(env: Any, mocks: dict[str, MagicMock]) -> None:
    await _ready(env)
    with patch("src.upgrades.job.releases.release_for_digest", AsyncMock(return_value=None)):
        [item] = (await run_advisor(now=NOW)).items
    assert (item.verdict, item.hold_kind, item.hold_reason, item.eligible_at) == (
        "hold",
        "unreleased",
        "unreleased build",
        None,
    )


@pytest.mark.parametrize(("value", "expected"), [("mon", "mon"), (" Sun ", "sun"), ("THU", "thu")])
def test_the_digest_weekday_setting_is_normalised(value: str, expected: str) -> None:
    from src.config import Settings

    s = Settings(_env_file=None, upgrade_advisor_digest_weekday=value, **_SETTINGS_BASE)  # type: ignore[call-arg, arg-type]
    assert s.upgrade_advisor_digest_weekday == expected


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("upgrade_advisor_digest_weekday", "monday"),
        ("upgrade_advisor_digest_weekday", ""),
        ("upgrade_advisor_batch_ttl_hours", 0),
    ],
)
def test_bad_advisor_email_settings_fail_at_load(field: str, value: object) -> None:
    from pydantic import ValidationError

    from src.config import Settings

    with pytest.raises(ValidationError, match=field.upper()):
        Settings(_env_file=None, **{field: value}, **_SETTINGS_BASE)  # type: ignore[arg-type]


_SETTINGS_BASE: dict[str, str] = {
    "openai_api_key": "k",
    "user_timezone": "UTC",
    "prometheus_url": "http://prom.test",
    "grafana_url": "http://grafana.test",
    "grafana_service_account_token": "t",
}


async def test_a_21_day_replay_sends_one_digest_and_one_urgent_email(env: Any, mocks: dict[str, MagicMock]) -> None:
    """The shape of 2026-11-07 to 11-27 (evaluation report F1): 21 daily runs, 16 with only held items, 5 with items
    to act on, traefik the one security fix. That was 21 emails; now it is one digest and one urgent email."""
    from tests.upgrades_fixtures import TRAEFIK_261128

    names = ["alpha", "beta", "gamma", "delta", "traefik", "loki", "openwebui"]
    Path(env.upgrade_advisor_config_path).write_text(_allow(names))
    env.user_timezone = "Europe/Amsterdam"
    start = datetime(2026, 11, 7, 6, 0, tzinfo=UTC)  # a Saturday; 07:00 CET
    unreleased = "sha256:" + "e" * 64
    # Day index -> containers with something to act on (each candidate first seen long before, so past the gate).
    actionable: dict[int, list[str]] = {3: ["alpha"], 4: ["alpha"], 9: ["beta", "gamma", "delta"], 19: ["traefik"]}
    actionable[20] = ["traefik"]
    day = 0

    def loki_digest(d: int) -> str:
        return f"sha256:{d:064x}"  # a new loki build every day: always too new

    async def get_container(c: Any) -> WudContainer:
        if c.name == "loki":
            return _wud(cand=loki_digest(day))
        if c.name == "openwebui":
            return _wud(cand=unreleased)
        return _wud(available=c.name in actionable.get(day, []))

    rel_old, rel_new = _release("v1.0.0", (1, 0, 0), 30), _release("v1.1.0", (1, 1, 0), 10)

    async def for_digest(c: Any, digest: str, rels: list[Release]) -> Release | None:
        if digest == unreleased:
            return None
        return rel_old if digest == OLD else rel_new

    async def reviewed(cand: Any) -> Review:
        if cand.container.name == "traefik":
            return Review.model_validate(TRAEFIK_261128)  # no security key: the GHSA links make it one
        return Review(verdict="upgrade", summary="fine")

    mocks["get"].side_effect = get_container
    mocks["review"].side_effect = reviewed
    conn = store.connect(env.upgrade_advisor_db_path)
    for n in ("alpha", "beta", "gamma", "delta", "traefik"):
        store.first_seen(conn, n, NEW, start - timedelta(days=10))
    conn.close()

    kinds: dict[int, str] = {}
    with patch("src.upgrades.job.releases.release_for_digest", AsyncMock(side_effect=for_digest)):
        for day in range(21):  # noqa: B007 - read by get_container
            summary = await run_advisor(now=start + timedelta(days=day))
            assert summary.aborted is None
            kinds[day] = summary.email_kind
            if summary.email_kind != "none":
                assert summary.approve_url is not None
                assert {i.container for i in summary.items if i.verdict in {"upgrade", "needs_you"}} == set(
                    actionable[day]
                )

    held_only = [d for d in range(21) if d not in actionable]
    assert len(held_only) == 16 and len(actionable) == 5
    assert all(kinds[d] == "none" for d in held_only)  # no email on any held-only day
    mondays = [d for d in range(21) if (start + timedelta(days=d)).weekday() == 0]
    assert mondays == [2, 9, 16]
    for week in range(3):  # at most one digest a week
        assert [kinds[d] for d in range(week * 7, week * 7 + 7)].count("digest") <= 1
    assert [d for d, k in kinds.items() if k == "digest"] == [9]  # the only Monday with something to do
    assert [d for d, k in kinds.items() if k == "urgent"] == [19]  # traefik, once
    assert mocks["send"].call_count == 2


async def test_a_sent_email_that_cannot_be_recorded_is_logged_and_the_run_still_succeeds(
    env: Any, mocks: dict[str, MagicMock], caplog: pytest.LogCaptureFixture
) -> None:
    await _ready(env)
    with patch("src.upgrades.job.store.mark_notified", side_effect=sqlite3.OperationalError("database is locked")):
        summary = await run_advisor(now=NOW)
    assert summary.email_kind == "digest" and summary.aborted is None
    assert mocks["send"].call_count == 1
    assert "Could not record the advisor's digest email (sent=True)" in caplog.text
