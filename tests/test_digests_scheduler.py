"""The image digest as the scheduler's third job, beside the weekly report and the Upgrade Advisor."""

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from prometheus_client import REGISTRY

import src.report.scheduler as sched_mod
from src.digests import store

T_SENT = 1_764_493_200.0  # 2026-11-30T09:00:00Z


@pytest.fixture(autouse=True)
def _clean(mock_settings: Any, tmp_path: Path) -> Iterator[None]:
    mock_settings.report_schedule_cron = ""
    mock_settings.upgrade_advisor_cron = ""
    mock_settings.incident_db_path = str(tmp_path / "incidents.db")
    sched_mod.stop_scheduler()
    yield
    sched_mod.stop_scheduler()


async def test_digest_job_scheduled_in_the_user_timezone(mock_settings: Any) -> None:
    mock_settings.image_digest_cron = "0 10 * * 1,4"
    mock_settings.user_timezone = "Europe/Amsterdam"
    sched_mod.start_scheduler()
    assert sched_mod._scheduler is not None
    job = sched_mod._scheduler.get_job("image_digest")
    assert job is not None
    assert str(job.trigger.timezone) == "Europe/Amsterdam"
    assert "day_of_week='mon,thu'" in str(job.trigger)
    assert sched_mod._scheduler.get_job("weekly_report") is None


async def test_empty_cron_turns_the_digest_off(mock_settings: Any) -> None:
    mock_settings.image_digest_cron = ""
    sched_mod.start_scheduler()
    assert sched_mod._scheduler is None


async def test_not_scheduled_without_pushover(mock_settings: Any, caplog: pytest.LogCaptureFixture) -> None:
    mock_settings.image_digest_cron = "0 10 * * 1,4"
    mock_settings.pushover_app_token = ""
    with caplog.at_level(logging.WARNING, logger="src.report.scheduler"):
        sched_mod.start_scheduler()
    assert sched_mod._scheduler is None
    assert "IMAGE_DIGEST_CRON" in caplog.text


async def test_not_scheduled_without_grafana(mock_settings: Any) -> None:
    mock_settings.image_digest_cron = "0 10 * * 1,4"
    mock_settings.grafana_url = ""
    sched_mod.start_scheduler()
    assert sched_mod._scheduler is None


async def test_digest_beside_the_report(mock_settings: Any) -> None:
    mock_settings.image_digest_cron = "0 10 * * 1,4"
    mock_settings.report_schedule_cron = "0 8 * * 1"
    sched_mod.start_scheduler()
    assert sched_mod._scheduler is not None
    assert sched_mod._scheduler.get_job("image_digest") is not None
    assert sched_mod._scheduler.get_job("weekly_report") is not None


async def test_last_success_gauge_seeded_from_the_store(mock_settings: Any) -> None:
    from datetime import UTC, datetime

    conn = store.connect(mock_settings.incident_db_path)
    store.record_checked(conn, now=datetime.fromtimestamp(T_SENT, tz=UTC))
    conn.close()
    mock_settings.image_digest_cron = "0 10 * * 1,4"
    sched_mod.start_scheduler()
    assert REGISTRY.get_sample_value("sre_assistant_image_digest_last_success_timestamp") == T_SENT


async def test_scheduled_job_never_raises_and_counts_the_error() -> None:
    before = REGISTRY.get_sample_value("sre_assistant_image_digest_runs_total", {"status": "error"}) or 0.0
    with patch("src.digests.job.run_image_digest", new=AsyncMock(side_effect=RuntimeError("boom"))):
        await sched_mod._scheduled_image_digest_job()
    after = REGISTRY.get_sample_value("sre_assistant_image_digest_runs_total", {"status": "error"})
    assert after == before + 1
