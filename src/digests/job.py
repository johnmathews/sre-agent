"""The image digest job: at most one push per run, and only when there is news.

The send rule (improvement plan 2026-11-28, section 2): push only when at least one of the three image rules has
something firing (after leaving out advised containers), and either the set changed since the last digest or the
last digest is ``RESEND_AFTER`` old. The set is compared by a fingerprint of each item's identifying labels, so a
stale image's days behind growing is not a change. The last digest is recorded only after Pushover accepted it, so
a failed push is tried again on the next run. A dry run decides and composes, and sends and records nothing.
"""

import asyncio
import hashlib
import json
import logging
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from langchain_core.tools import ToolException

from src.config import get_settings
from src.digests import images, store
from src.digests.images import GrafanaShapeError, ImageItem
from src.digests.message import Push, compose
from src.incidents import pushover
from src.observability.metrics import IMAGE_DIGEST_LAST_SUCCESS, IMAGE_DIGEST_RUNS_TOTAL
from src.upgrades.textutil import clean_text

logger = logging.getLogger(__name__)

RESEND_AFTER = timedelta(days=7)
NO_STORE = "INCIDENT_DB_PATH is not set"

DigestStatus = Literal["sent", "skipped", "error", "dry_run"]


@dataclass(frozen=True)
class DigestRun:
    """How a run ended. ``would_send`` is the decision (set on a dry run, and on a real run that sent)."""

    status: DigestStatus
    reason: str
    push: Push | None = None
    would_send: bool = False
    fingerprint: str | None = None


def is_image_digest_configured() -> bool:
    """True when Grafana, the SRE agent's Pushover application and the incidents database are all set."""
    s = get_settings()
    return bool(
        s.grafana_url
        and s.grafana_service_account_token
        and s.pushover_app_token
        and s.pushover_user_key
        and s.incident_db_path
    )


def fingerprint(items: Sequence[ImageItem]) -> str:
    """A hash of the sorted identifying label sets: the same items in any order give the same value."""
    keys = sorted(json.dumps([item.kind, [list(pair) for pair in item.labels]]) for item in items)
    return hashlib.sha256("\n".join(keys).encode()).hexdigest()


def decide(items: Sequence[ImageItem], fp: str, state: store.DigestState | None, now: datetime) -> tuple[bool, str]:
    """Whether to send, and why (in words for the log and the dry run)."""
    if not items:
        return False, "nothing firing"
    if state is None or state.fingerprint is None or state.sent_at is None:
        return True, "first digest"
    if fp != state.fingerprint:
        return True, "the set changed"
    age = now - state.sent_at
    if age >= RESEND_AFTER:
        return True, f"unchanged for {age.days} days (resent every {RESEND_AFTER.days} days)"
    return False, f"unchanged since the digest of {state.sent_at:%Y-%m-%d %H:%M} UTC"


async def _in_store[T](db_path: str, fn: Callable[[sqlite3.Connection], T]) -> T:
    """Run one store call on its own connection in a worker thread."""

    def run() -> T:
        conn = store.connect(db_path)
        try:
            return fn(conn)
        finally:
            conn.close()

    return await asyncio.to_thread(run)


def _error(reason: str, *, dry_run: bool) -> DigestRun:
    logger.error("Image digest failed: %s", reason)
    if not dry_run:
        IMAGE_DIGEST_RUNS_TOTAL.labels(status="error").inc()
    return DigestRun(status="error", reason=reason)


def _succeeded(status: Literal["sent", "skipped"], now: datetime) -> None:
    IMAGE_DIGEST_RUNS_TOTAL.labels(status=status).inc()
    IMAGE_DIGEST_LAST_SUCCESS.set(now.timestamp())


async def run_image_digest(*, dry_run: bool = False, now: datetime | None = None) -> DigestRun:
    """Read the three rules, decide, and send at most one push. Never raises for Grafana, store or Pushover
    failures: those come back as ``status="error"`` and are logged and counted."""
    now = now or datetime.now(UTC)
    db_path = get_settings().incident_db_path
    if not db_path and not dry_run:
        return _error(f"{NO_STORE}; the digest cannot remember what it sent", dry_run=dry_run)

    try:
        firing = await images.collect()
    except (ToolException, GrafanaShapeError) as exc:
        return _error(clean_text(str(exc)), dry_run=dry_run)
    if len(firing.missing_rules) == len(images.RULES):
        return _error("the three image rules were not found in Grafana (renamed or deleted?)", dry_run=dry_run)

    state: store.DigestState | None = None
    if db_path:
        try:
            state = await _in_store(db_path, store.get_state)
        except Exception as exc:
            return _error(f"could not read the digest state ({type(exc).__name__}: {exc})", dry_run=dry_run)

    fp = fingerprint(firing.items)
    send, reason = decide(firing.items, fp, state, now)
    if not db_path:
        reason = f"{reason} (no store: {NO_STORE})"
    settings = get_settings()
    push = compose(firing, settings.image_digest_cron, settings.image_digest_dashboard_url) if firing.items else None
    logger.info(
        "Image digest: %d item(s) firing, %d left out; %s: %s",
        len(firing.items),
        len(firing.left_out),
        "send" if send else "skip",
        reason,
    )

    if dry_run:
        return DigestRun(status="dry_run", reason=reason, push=push, would_send=send, fingerprint=fp)

    if not send or push is None:
        try:
            await _in_store(db_path, lambda conn: store.record_checked(conn, now=now))
        except Exception as exc:
            return _error(f"could not record the run ({type(exc).__name__}: {exc})", dry_run=dry_run)
        _succeeded("skipped", now)
        return DigestRun(status="skipped", reason=reason, fingerprint=fp)

    result = await pushover.send(push.title, push.message, push.url, push.url_title)
    if not result.ok:
        return _error(f"push not sent: {result.detail}", dry_run=dry_run)
    count = len(firing.items)
    try:
        await _in_store(db_path, lambda conn: store.record_sent(conn, fingerprint=fp, item_count=count, now=now))
    except Exception as exc:
        return _error(
            f"push sent but not recorded ({type(exc).__name__}: {exc}); the next run may send it again",
            dry_run=dry_run,
        )
    logger.info("Image digest sent (%s): %s", result.detail, push.title)
    _succeeded("sent", now)
    return DigestRun(status="sent", reason=reason, push=push, would_send=True, fingerprint=fp)


__all__ = ["RESEND_AFTER", "DigestRun", "decide", "fingerprint", "is_image_digest_configured", "run_image_digest"]
