"""APScheduler integration for the background jobs: the weekly report, the Upgrade Advisor and the image digest.

Uses AsyncIOScheduler with CronTrigger, each cron in ``USER_TIMEZONE``. No-ops gracefully if no job is usable.
"""

import asyncio
import contextlib
import logging
import time

from apscheduler.schedulers.asyncio import AsyncIOScheduler  # type: ignore[import-untyped]
from apscheduler.triggers.cron import CronTrigger  # type: ignore[import-untyped]

from src.config import get_settings
from src.observability.metrics import (
    CLOUDFLARE_EXPORT_LAST_SUCCESS,
    CLOUDFLARE_EXPORT_RUNS_TOTAL,
    IMAGE_DIGEST_LAST_SUCCESS,
    IMAGE_DIGEST_RUNS_TOTAL,
    REPORT_DURATION,
    REPORTS_TOTAL,
    UPGRADE_LAST_SUCCESS,
    UPGRADE_RUNS_TOTAL,
)
from src.report.email import is_email_configured, send_report_email
from src.report.generator import generate_report

# crontab(5) numbers weekdays from Sunday (0 and 7 are Sunday, 1 is Monday); APScheduler's from_crontab numbers them
# from Monday = 0, so "1,4" fired on Tuesday and Friday. Numbers are turned into names, which mean the same to both.
_WEEKDAY_NAMES = ("sun", "mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _weekday_number(text: str) -> int:
    value = int(text)
    if not 0 <= value <= 7:
        raise ValueError(f"weekday {value} is outside 0-7")
    return value


def crontab_weekdays(field: str) -> str:
    """A crontab day-of-week field with every number written as a day name, so APScheduler reads it as cron does.

    Names, ``*`` and name ranges pass through. A numeric range or step becomes the list of its days, so a range
    across Sunday (``5-7``, ``0-2``) needs no wrap-around support.
    """
    parts: list[str] = []
    for part in field.split(","):
        base, _, step_text = part.partition("/")
        if any(c.isalpha() for c in base) or (base == "*" and not step_text):
            if step_text:
                raise ValueError(f"a step on a named weekday is not supported: {part!r}")
            parts.append(part)
            continue
        step = int(step_text) if step_text else 1
        if step < 1:
            raise ValueError(f"weekday step must be at least 1: {part!r}")
        if base == "*":
            first, last = 0, 6
        elif "-" in base:
            start, end = base.split("-", 1)
            first, last = _weekday_number(start), _weekday_number(end)
            if first > last:
                raise ValueError(f"weekday range runs backwards: {part!r}")
        else:
            first = last = _weekday_number(base)
        if step_text and "-" not in base and base != "*":
            last = 6
        names = [_WEEKDAY_NAMES[day] for day in range(first, last + 1, step)]
        parts.extend(name for name in names if name not in parts)
    return ",".join(parts)


def cron_trigger(expr: str, timezone: str) -> CronTrigger:
    """``CronTrigger.from_crontab`` with crontab's weekday numbers (see ``crontab_weekdays``)."""
    fields = expr.split()
    if len(fields) == 5:
        fields[4] = crontab_weekdays(fields[4])
    return CronTrigger.from_crontab(" ".join(fields), timezone=timezone)


logger = logging.getLogger(__name__)

_scheduler: AsyncIOScheduler | None = None


_MAX_NARRATIVE_RETRY_SECONDS = 21_600  # 6 hours


async def _scheduled_report_job() -> None:
    """Async job executed by the scheduler: generate report, email, record metrics."""
    start = time.monotonic()
    try:
        result = await generate_report(
            max_narrative_retry_seconds=_MAX_NARRATIVE_RETRY_SECONDS,
        )
        if is_email_configured():
            emailed = await asyncio.to_thread(send_report_email, result.markdown, result.html, result.subject)
            if emailed:
                logger.info("Scheduled report emailed successfully")
            else:
                logger.warning("Scheduled report generated but email failed")
        else:
            logger.info("Scheduled report generated (email not configured)")

        duration = time.monotonic() - start
        REPORTS_TOTAL.labels(trigger="scheduled", status="success").inc()
        REPORT_DURATION.observe(duration)
    except Exception:
        duration = time.monotonic() - start
        REPORTS_TOTAL.labels(trigger="scheduled", status="error").inc()
        REPORT_DURATION.observe(duration)
        logger.exception("Scheduled report generation failed")


async def _scheduled_advisor_job() -> None:
    """Run the Upgrade Advisor; an unexpected exception is logged and counted, never raised into the scheduler."""
    try:
        from src.upgrades.job import run_advisor  # lazy: the weekly report path must not import the advisor stack

        await run_advisor()
    except Exception:
        UPGRADE_RUNS_TOTAL.labels(status="error").inc()
        logger.exception("Scheduled upgrade advisor run failed")


def _seed_advisor_last_success(db_path: str) -> None:
    """Set the advisor's last-success gauge from the store, so a restart does not reset it to 0 (and page)."""
    from src.upgrades import store  # lazy, see _scheduled_advisor_job

    try:
        conn = store.connect(db_path)
        try:
            last = store.get_last_success(conn)
        finally:
            conn.close()
    except Exception:
        logger.exception("Could not read the advisor's last successful run time; the gauge starts at 0")
        return
    if last is not None:
        UPGRADE_LAST_SUCCESS.set(last.timestamp())


async def _scheduled_image_digest_job() -> None:
    """Run the image digest; an unexpected exception is logged and counted, never raised into the scheduler."""
    try:
        from src.digests.job import run_image_digest  # lazy, see _scheduled_advisor_job

        await run_image_digest()
    except Exception:
        IMAGE_DIGEST_RUNS_TOTAL.labels(status="error").inc()
        logger.exception("Scheduled image digest run failed")


async def _scheduled_cloudflare_export_job() -> None:
    """Push Cloudflare's finished 3-hour windows to Loki; an exception is logged and counted, never raised."""
    try:
        from src.report.cloudflare_export import export_cloudflare  # lazy, see _scheduled_advisor_job

        result = await export_cloudflare()
        CLOUDFLARE_EXPORT_RUNS_TOTAL.labels(status=result.state).inc()
        if result.state == "ok":
            CLOUDFLARE_EXPORT_LAST_SUCCESS.set(time.time())
    except Exception:
        CLOUDFLARE_EXPORT_RUNS_TOTAL.labels(status="error").inc()
        logger.exception("Scheduled Cloudflare export failed")


def _cloudflare_export_configured() -> bool:
    settings = get_settings()
    return all(
        (
            settings.cloudflare_analytics_token,
            settings.cloudflare_account_id,
            settings.report_cloudflare_hosts,
            settings.loki_url,
        )
    )


def _seed_image_digest_last_success(db_path: str) -> None:
    """Set the image digest's last-success gauge from its stored state, so a restart does not reset it to 0."""
    from src.digests import store  # lazy, see _scheduled_advisor_job

    try:
        conn = store.connect(db_path)
        try:
            state = store.get_state(conn)
        finally:
            conn.close()
    except Exception:
        logger.exception("Could not read the image digest's last successful run time; the gauge starts at 0")
        return
    if state is not None and state.checked_at is not None:
        IMAGE_DIGEST_LAST_SUCCESS.set(state.checked_at.timestamp())


def start_scheduler() -> None:
    """Start the APScheduler if the report, advisor, image digest or Cloudflare export cron expression is usable."""
    global _scheduler  # noqa: PLW0603

    from src.digests.job import is_image_digest_configured  # lazy, see _scheduled_advisor_job
    from src.upgrades.config import is_advisor_configured  # lazy, see _scheduled_advisor_job

    settings = get_settings()
    if is_advisor_configured():
        _seed_advisor_last_success(settings.upgrade_advisor_db_path)
    advisor_cron = settings.upgrade_advisor_cron
    advisor_enabled = bool(advisor_cron) and is_advisor_configured()
    if advisor_cron and not advisor_enabled:
        logger.warning("UPGRADE_ADVISOR_CRON is set but the advisor is not fully configured; job not scheduled")
    digest_cron = settings.image_digest_cron
    digest_enabled = bool(digest_cron) and is_image_digest_configured()
    if digest_cron and not digest_enabled:
        logger.warning(
            "IMAGE_DIGEST_CRON is set but Grafana, Pushover or INCIDENT_DB_PATH is not configured; job not scheduled"
        )
    if digest_enabled:
        _seed_image_digest_last_success(settings.incident_db_path)
    export_cron = settings.cloudflare_export_cron
    export_enabled = bool(export_cron) and _cloudflare_export_configured()
    if not settings.report_schedule_cron and not advisor_enabled and not digest_enabled and not export_enabled:
        logger.info(
            "Scheduler disabled (REPORT_SCHEDULE_CRON, UPGRADE_ADVISOR_CRON, IMAGE_DIGEST_CRON and "
            "CLOUDFLARE_EXPORT_CRON not usable)"
        )
        return

    _scheduler = AsyncIOScheduler()
    if settings.report_schedule_cron:
        _scheduler.add_job(
            _scheduled_report_job,
            trigger=cron_trigger(settings.report_schedule_cron, settings.user_timezone),
            id="weekly_report",
            name="Weekly Reliability Report",
            replace_existing=True,
        )
        logger.info("Report job scheduled with cron: %s (%s)", settings.report_schedule_cron, settings.user_timezone)
    if advisor_enabled:
        _scheduler.add_job(
            _scheduled_advisor_job,
            trigger=cron_trigger(advisor_cron, settings.user_timezone),
            id="upgrade_advisor",
            name="Upgrade Advisor",
            replace_existing=True,
        )
        logger.info("Upgrade advisor job scheduled with cron: %s (%s)", advisor_cron, settings.user_timezone)
    if digest_enabled:
        _scheduler.add_job(
            _scheduled_image_digest_job,
            trigger=cron_trigger(digest_cron, settings.user_timezone),
            id="image_digest",
            name="Image digest",
            replace_existing=True,
        )
        logger.info("Image digest job scheduled with cron: %s (%s)", digest_cron, settings.user_timezone)
    if export_enabled:
        _scheduler.add_job(
            _scheduled_cloudflare_export_job,
            trigger=cron_trigger(export_cron, "UTC"),
            id="cloudflare_export",
            name="Cloudflare export to Loki",
            replace_existing=True,
        )
        logger.info("Cloudflare export job scheduled with cron: %s (UTC)", export_cron)
    _scheduler.start()


def stop_scheduler() -> None:
    """Gracefully shut down the scheduler if it is running."""
    global _scheduler  # noqa: PLW0603

    if _scheduler is not None:
        with contextlib.suppress(Exception):
            _scheduler.shutdown(wait=False)
        logger.info("Report scheduler stopped")
        _scheduler = None
