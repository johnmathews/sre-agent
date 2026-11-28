"""The daily Upgrade Advisor run: find pending updates, review them, record verdicts, then decide what to email.

The run is daily; the email is not. ``plan_email`` picks a weekly digest (when something needs the approver), an
urgent email (a new security fix) or nothing, and only what the email carries is batched and marked as emailed.
"""

import asyncio
import logging
import sqlite3
import time
from collections.abc import Collection
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from urllib.parse import quote
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ValidationError

from src.config import WEEKDAYS, get_settings
from src.observability.metrics import UPGRADE_LAST_SUCCESS, UPGRADE_RUNS_TOTAL, UPGRADE_VERDICTS_TOTAL
from src.report.email import is_email_configured, send_report_email
from src.upgrades import email as upgrade_email
from src.upgrades import releases, review, store, verify, wud
from src.upgrades.config import AdvisedContainer, load_allowlist
from src.upgrades.models import DeployRecord, Verdict, VerdictRecord
from src.upgrades.registry import RegistryError
from src.upgrades.releases import Release, ReleaseLookupError
from src.upgrades.review import Candidate, Review
from src.upgrades.textutil import clean_text

logger = logging.getLogger(__name__)

# A stored review of an unchanged candidate is reused for this long, then the model is asked again (so a regression
# reported since can still turn it into a hold).
REVIEW_REUSE_FOR = timedelta(days=7)
NON_DIGEST_HOLD = "tag change offered by WUD; digest-only policy"
# Deploy results shown in the first email when no email has been sent before.
FIRST_RESULTS_WINDOW = timedelta(days=7)
ACTIONABLE: frozenset[Verdict] = frozenset({"upgrade", "needs_you"})

EmailKind = Literal["digest", "urgent", "none"]
HoldKind = Literal["too_new", "unreleased", "tag_change", "model"]


class ItemResult(BaseModel):
    """What happened to one container in a run (containers with nothing pending are not listed)."""

    container: str
    verdict: Verdict | None = None
    review: Review | None = None
    hold_reason: str | None = None
    error: str | None = None
    verdict_id: int | None = None
    running_version: str | None = None
    candidate_version: str | None = None
    candidate_digest: str | None = None
    # Why a hold waits: the gate (too new, unreleased build, a tag change) or the model's own verdict.
    hold_kind: HoldKind | None = None
    eligible_at: datetime | None = None  # a "too_new" hold: when the gate lets it through
    security: bool = False  # the review fixes a published vulnerability (review.is_security)


class RunSummary(BaseModel):
    """Everything one run produced.

    ``email_kind`` is what the run emails (or, on a dry run, would email). On an urgent email ``items`` holds only the
    security items that email carries; otherwise it holds every pending container, less any the approver declined.
    """

    email_kind: EmailKind = "none"
    items: list[ItemResult] = []
    batch_id: str | None = None
    approve_url: str | None = None
    outcomes: list[DeployRecord] = []
    outcome_containers: dict[int, str] = {}  # deploy id -> container name
    aborted: str | None = None  # class name (or EmailNotSent) when the run aborted or a required email was not sent


async def _send(subject: str, markdown: str, html_body: str) -> bool:
    """Send the email; ``False`` (logged at error level) when it was not configured or not sent."""
    if not is_email_configured():
        logger.error("Upgrade advisor email not configured; NOT sent: %s", subject)
        return False
    if not await asyncio.to_thread(send_report_email, markdown, html_body, subject):
        logger.error("Upgrade advisor email failed to send: %s", subject)
        return False
    return True


class _ReleaseCache:
    """One ``list_releases`` call per GitHub repo per run (a failure is remembered and re-raised)."""

    def __init__(self) -> None:
        self._ok: dict[str, list[Release]] = {}
        self._failed: dict[str, Exception] = {}

    async def get(self, github_repo: str) -> list[Release]:
        if github_repo in self._failed:
            raise self._failed[github_repo]
        if github_repo not in self._ok:
            try:
                self._ok[github_repo] = await releases.list_releases(github_repo)
            except Exception as exc:
                self._failed[github_repo] = exc
                raise
        return self._ok[github_repo]


async def _review_one(
    conn: sqlite3.Connection,
    c: AdvisedContainer,
    now: datetime,
    min_age: timedelta,
    cache: _ReleaseCache,
    *,
    persist: bool = True,
) -> ItemResult | None:
    """Review one container; ``None`` when nothing is pending. With ``persist=False`` (dry run) no verdict row is
    saved: the newest verdict of a container supersedes older approval links, so a dry run must not create one."""
    record = await wud.get_container(c)
    if not record.update_available:
        return None
    if not record.candidate_digest or not record.running_digest:
        logger.error("WUD reported an update without digests for %s", c.name)
        return ItemResult(container=c.name, error="WUD reported an update without digests")
    if record.candidate_digest == record.running_digest:
        return None
    running: str = record.running_digest
    candidate: str = record.candidate_digest

    def save(
        verdict: Verdict,
        summary: str,
        details: dict[str, object],
        running_version: str | None,
        candidate_version: str | None,
    ) -> int | None:
        if not persist:
            return None
        return store.save_verdict(
            conn,
            container=c.name,
            running_digest=running,
            candidate_digest=candidate,
            running_version=running_version,
            candidate_version=candidate_version,
            verdict=verdict,
            summary=summary,
            details=details,
            now=now,
        )

    def hold(
        reason: str,
        kind: HoldKind,
        running_version: str | None = None,
        candidate_version: str | None = None,
        eligible: datetime | None = None,
    ) -> ItemResult:
        vid = save("hold", reason, {}, running_version, candidate_version)
        return ItemResult(
            container=c.name,
            verdict="hold",
            hold_reason=reason,
            verdict_id=vid,
            running_version=running_version,
            candidate_version=candidate_version,
            candidate_digest=candidate,
            hold_kind=kind,
            eligible_at=eligible,
        )

    if record.update_kind != "digest":
        return hold(NON_DIGEST_HOLD, "tag_change")

    first_seen_at = store.first_seen(conn, c.name, candidate, now)
    all_releases = await cache.get(c.github_repo)
    running_release = await releases.release_for_digest(c, running, all_releases)
    candidate_release = await releases.release_for_digest(c, candidate, all_releases)
    notes = (
        releases.releases_between(all_releases, running_release.version, candidate_release.version)
        if running_release and candidate_release
        else []
    )
    issues = (
        await releases.regression_issues(c.github_repo, candidate_release.tag, candidate_release.published_at)
        if candidate_release
        else []
    )
    cand = Candidate(
        container=c,
        wud_id=record.id,
        running_digest=running,
        candidate_digest=candidate,
        running_release=running_release,
        candidate_release=candidate_release,
        first_seen_at=first_seen_at,
        notes=notes,
        issues=issues,
    )
    running_version = running_release.tag if running_release else None
    candidate_version = candidate_release.tag if candidate_release else None
    reason = review.gate(cand, now, min_age)
    if reason is not None:
        if reason == review.UNRELEASED:
            return hold(reason, "unreleased", running_version, candidate_version)
        return hold(reason, "too_new", running_version, candidate_version, review.eligible_at(cand, min_age))

    def item(result: Review, verdict_id: int | None) -> ItemResult:
        return ItemResult(
            container=c.name,
            verdict=result.verdict,
            review=result,
            hold_reason=result.summary if result.verdict == "hold" else None,
            verdict_id=verdict_id,
            running_version=running_version,
            candidate_version=candidate_version,
            candidate_digest=candidate,
            hold_kind="model" if result.verdict == "hold" else None,
            security=review.is_security(result),
        )

    stored = store.verdict_for(conn, c.name, running, candidate)
    previous = _stored_review(conn, stored)
    if stored is not None and previous is not None and now - stored.created_at < REVIEW_REUSE_FOR:
        logger.info("Upgrade review of %s reused from verdict %d (%s)", c.name, stored.id, stored.verdict)
        return item(previous, stored.id)
    result = await review.review(cand)
    details = result.model_dump(mode="json")
    if stored is not None and previous is not None and previous.verdict == result.verdict:
        # Same verdict: refresh the row in place, so the approve link already emailed for it stays valid.
        if persist:
            store.refresh_verdict(conn, stored.id, summary=result.summary, details=details, now=now)
        return item(result, stored.id)
    return item(result, save(result.verdict, result.summary, details, running_version, candidate_version))


def _stored_review(conn: sqlite3.Connection, stored: VerdictRecord | None) -> Review | None:
    """The model review a stored verdict holds, when it may be reused: it parses as a review with the row's verdict,
    the review did not fail, and no other verdict of the container is newer (reusing an older row would leave that
    newer one superseding the link). ``None`` for gate holds, failed reviews and anything unreadable."""
    if stored is None:
        return None
    try:
        previous = Review.model_validate(stored.details)
    except ValidationError:
        return None  # a gate hold (details {}) or a row from an older shape
    if previous.verdict != stored.verdict or review.is_failure(previous):
        return None
    latest = store.latest_verdict_for_container(conn, stored.container)
    if latest is None or latest.id != stored.id:
        return None
    return previous


def _persist_last_success(db_path: str, at: datetime) -> None:
    """Store the success time so a restart can seed the gauge; failure is logged, the run still counts."""
    try:
        conn = store.connect(db_path)
        try:
            store.set_last_success(conn, at)
        finally:
            conn.close()
    except Exception:
        logger.exception("Could not persist the advisor's last successful run time")


def _abort_metric() -> None:
    UPGRADE_RUNS_TOTAL.labels(status="error").inc()


# Our own clients build these messages from cleaned, bounded text, so they may be shown; anything else could carry
# arbitrary text and is reduced to its class name.
_OWN_ERRORS = (wud.WudError, RegistryError, ReleaseLookupError)


def _item_error(exc: Exception) -> str:
    if isinstance(exc, _OWN_ERRORS):
        return f"{type(exc).__name__}: {clean_text(str(exc))}"
    return type(exc).__name__


async def _abort(kind: str, send_email: bool) -> RunSummary:  # noqa: FBT001
    """A run that cannot continue: error metric, an abort email naming the exception class, nothing else."""
    _abort_metric()
    if send_email:
        await _send(*upgrade_email.render_abort(kind))
    return RunSummary(aborted=kind)


def plan_email(
    summary: RunSummary,
    today: date,
    notified: Collection[str],
    *,
    digest_weekday: int,
    digest_overdue: bool = False,
) -> EmailKind:
    """What this run emails. Pure: ``today`` is the date in the user's timezone, ``notified`` the containers whose
    current candidate has already been emailed, ``digest_weekday`` 0 for Monday, and ``digest_overdue`` true while a
    digest that failed to send is still owed.

    - ``digest``: the digest day (or an overdue digest) and something to do: an item to approve or decide, or a
      container that could not be reviewed. Held items and deploy results alone never cause one.
    - ``urgent``: an item to approve or decide that fixes a security issue and has not been emailed yet.
    - ``none``: anything else. A digest day that is also urgent sends one digest, which carries the security item.
    """
    actionable = [i for i in summary.items if i.error is None and i.verdict in ACTIONABLE]
    errors = [i for i in summary.items if i.error is not None]
    if (today.weekday() == digest_weekday or digest_overdue) and (actionable or errors):
        return "digest"
    if any(i.security and i.container not in notified for i in actionable):
        return "urgent"
    return "none"


def _actionable(items: list[ItemResult]) -> list[ItemResult]:
    return [i for i in items if i.error is None and i.verdict in ACTIONABLE]


def _drop_declined(conn: sqlite3.Connection, items: list[ItemResult]) -> list[ItemResult]:
    """Leave out every item whose candidate the approver declined: it is never emailed again."""
    kept: list[ItemResult] = []
    for i in items:
        if i.candidate_digest and i.error is None and store.declined(conn, i.container, i.candidate_digest):
            logger.info("Upgrade of %s to %s was declined; not emailed again", i.container, i.candidate_digest[:19])
            continue
        kept.append(i)
    return kept


def _batch(conn: sqlite3.Connection, summary: RunSummary, now: datetime) -> None:
    """Put the email's actionable items in one new batch. An item already in a batch (an urgent email, or a send that
    failed) is cloned into a new row, so this email's link carries it and the older link is superseded."""
    settings = get_settings()
    carried = [i for i in _actionable(summary.items) if i.verdict_id is not None]
    if not carried:
        return
    for i in carried:
        assert i.verdict_id is not None  # noqa: S101 - filtered above
        v = store.get_verdict(conn, i.verdict_id)
        if v is None:
            msg = f"verdict {i.verdict_id} of {i.container} is unreadable"
            raise LookupError(msg)
        if v.batch_id is not None:
            i.verdict_id = store.clone_verdict(conn, v.id)
    ttl = timedelta(hours=settings.upgrade_advisor_batch_ttl_hours)
    batch_id, token = store.create_batch(conn, [i.verdict_id for i in carried if i.verdict_id is not None], now, ttl)
    base = settings.upgrade_advisor_public_base_url.rstrip("/")
    summary.batch_id = batch_id
    # The token goes in the fragment: browsers never send it, so it never reaches a request log.
    summary.approve_url = f"{base}/upgrades/batches/{batch_id}#token={quote(token, safe='')}"


async def _review_all(
    containers: list[AdvisedContainer],
    now: datetime,
    items: list[ItemResult],
    db_path: str,
    send_email: bool,  # noqa: FBT001
) -> RunSummary:
    """Review every container (one failing is an error item), decide the email, batch what it carries and collect
    the deploys since the last email. Anything raised here outside the per-container loop (opening the store, the
    plan, the batch, the outcome lookup) aborts the run."""
    settings = get_settings()
    min_age = timedelta(hours=settings.upgrade_advisor_min_age_hours)
    cache = _ReleaseCache()
    conn = store.connect(db_path)
    try:
        for c in containers:
            try:
                item = await _review_one(conn, c, now, min_age, cache, persist=send_email)
            except Exception as exc:
                logger.exception("Upgrade review of %s failed", c.name)
                items.append(ItemResult(container=c.name, error=_item_error(exc)))
                continue
            if item is not None:
                items.append(item)
                if item.verdict:
                    UPGRADE_VERDICTS_TOTAL.labels(verdict=item.verdict).inc()

        summary = RunSummary(items=_drop_declined(conn, items))
        notified = {
            i.container
            for i in _actionable(summary.items)
            if i.candidate_digest and store.was_notified(conn, i.container, i.candidate_digest)
        }
        summary.email_kind = plan_email(
            summary,
            now.astimezone(ZoneInfo(settings.user_timezone)).date(),
            notified,
            digest_weekday=WEEKDAYS.index(settings.upgrade_advisor_digest_weekday),
            digest_overdue=store.digest_overdue_since(conn) is not None,
        )
        if summary.email_kind == "urgent":  # the urgent email carries only the security fixes not yet emailed
            summary.items = [i for i in _actionable(summary.items) if i.security and i.container not in notified]
        if send_email and summary.email_kind != "none":
            _batch(conn, summary, now)
        summary.outcomes = store.deploys_since(conn, store.last_email_sent(conn) or now - FIRST_RESULTS_WINDOW)
        for deploy in summary.outcomes:
            verdict = store.get_verdict(conn, deploy.verdict_id)
            if verdict:
                summary.outcome_containers[deploy.id] = verdict.container
    finally:
        conn.close()
    return summary


def _record_send(db_path: str, summary: RunSummary, now: datetime, sent: bool) -> None:  # noqa: FBT001
    """After a send: mark what the email carried as emailed, or remember an unsent digest so the next run sends it.

    Failure is logged; the email itself was (or was not) sent either way.
    """
    try:
        conn = store.connect(db_path)
        try:
            if sent:
                ids = [i.verdict_id for i in _actionable(summary.items) if i.verdict_id is not None]
                store.mark_notified(conn, ids, now)
                store.record_email_sent(conn, now, digest=summary.email_kind == "digest")
            elif summary.email_kind == "digest":
                store.set_digest_overdue(conn, now)
        finally:
            conn.close()
    except Exception:
        logger.exception("Could not record the advisor's %s email (sent=%s)", summary.email_kind, sent)


async def run_advisor(now: datetime | None = None, send_email: bool = True) -> RunSummary:  # noqa: FBT001, FBT002
    """Run the advisor once. With ``send_email=False`` (dry run) nothing is sent, no verdict row, batch or token is
    created, nothing is marked as emailed (first-seen times are still recorded) and pending deploy verifications are
    left alone; ``email_kind`` still says what a real run would send."""
    started = time.monotonic()
    settings = get_settings()
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        msg = "now must be timezone-aware"
        raise ValueError(msg)
    try:
        containers = load_allowlist(settings.upgrade_advisor_config_path)
    except Exception as exc:
        kind = type(exc).__name__
        logger.exception("Upgrade advisor allowlist could not be loaded: %s", kind)
        return await _abort(kind, send_email)

    items: list[ItemResult] = []
    if send_email:
        try:
            await verify.verify_pending()
        except Exception as exc:
            logger.exception("verify_pending failed; continuing with the review")
            items.append(ItemResult(container="deploy verification", error=_item_error(exc)))

    try:
        summary = await _review_all(containers, now, items, settings.upgrade_advisor_db_path, send_email)
    except Exception as exc:  # store, batch or outcome lookup failed: same path as an unreadable allowlist
        kind = type(exc).__name__
        logger.exception("Upgrade advisor run failed after the reviews: %s", kind)
        return await _abort(kind, send_email)

    if send_email and summary.email_kind != "none":
        sent = await _send(*upgrade_email.render(summary))
        _record_send(settings.upgrade_advisor_db_path, summary, now, sent)
        if not sent:
            _abort_metric()
            summary.aborted = "EmailNotSent"
            return summary
    UPGRADE_RUNS_TOTAL.labels(status="success").inc()
    finished = datetime.now(UTC)
    UPGRADE_LAST_SUCCESS.set(finished.timestamp())
    if send_email:  # a dry run is not a run the staleness alert should count after a restart
        _persist_last_success(settings.upgrade_advisor_db_path, finished)
    logger.info(
        "Upgrade advisor run finished in %.1fs: %d items, email %s%s",
        time.monotonic() - started,
        len(items),
        summary.email_kind,
        "" if send_email else " (dry run: not sent)",
    )
    return summary
