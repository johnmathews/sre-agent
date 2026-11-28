"""Render the Upgrade Advisor's emails (plain text and HTML): one short card per app.

The weekly digest and the urgent email share one layout: an approve button, then the sections "To approve", "To
decide", "Couldn't review", "Deployed since the last email" and "Waiting" (empty ones left out). A card shows the
container, ``running → candidate``, the model's summary cut to one sentence, at most three risks and one line of
links labelled from their URLs. The full review stays on the approve page. Every email ends with ``advisor_sent_by``.
"""

import html
import re
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from src.config import get_settings
from src.provenance import sent_by
from src.report.generator import (
    _BODY_STYLE,
    _BULLET_STYLE,
    _CONTAINER_STYLE,
    _FOOTER_STYLE,
    _H2_STYLE,
    _HEADER_STYLE,
    _SECTION_STYLE,
)
from src.upgrades.models import DeployRecord

if TYPE_CHECKING:  # job imports this module; the types are only needed for annotations
    from src.upgrades.job import ItemResult, RunSummary

WARNING_PREFIX = "warning: "
RESULTS_HEADING = "Deployed since the last email"
# Shown under the approve link and on the page after approving, so nobody waits for an email that only comes on failure.
AFTER_APPROVAL_HEADING = "What happens after you approve"
AFTER_APPROVAL = (
    "The advisor deploys each approved upgrade then checks it a few minutes later.",
    "If a check fails then the advisor emails you immediately.",
    "The next advisor email lists the results.",
)
SUMMARY_LIMIT = 200
RISK_LIMIT = 160
MAX_RISKS = 3
MAX_LINKS = 5
_DAY_NAMES = {
    "mon": "Mondays",
    "tue": "Tuesdays",
    "wed": "Wednesdays",
    "thu": "Thursdays",
    "fri": "Fridays",
    "sat": "Saturdays",
    "sun": "Sundays",
}
# Plain words for each deploy outcome; the raw codes stay in the store, logs and metrics.
_OUTCOME_TEXT = {
    "ok": "upgraded and verified",
    "failed": "upgrade failed",
    "digest_mismatch": "running a different version than approved",
    "skipped": "skipped, not deployed",
    "pending_verify": "deployed, checks not run yet",
    "triggering": "deploy still in progress",
}
_WAITING_TEXT = {"unreleased": "no release yet", "tag_change": "tag change, digest-only policy"}

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")
_RELEASE_TAG = re.compile(r"/releases/tag/([^/?#]+)")
_MIGRATION = re.compile(r"/migrat(e|ion)")
_ISSUE = re.compile(r"/issues/(\d+)")
_GHSA = re.compile(r"GHSA-", re.IGNORECASE)
_GITHUB_ADVISORY = re.compile(r"^(https://github\.com/[^/]+/[^/]+/security/advisories)/GHSA-", re.IGNORECASE)

# Inline styles (email clients ignore <style> blocks); the shared ones come from the weekly report.
_BUTTON_STYLE = (
    "display: inline-block; background-color: #4361ee; color: #ffffff; text-decoration: none; font-weight: 600; "
    "padding: 10px 18px; border-radius: 6px; margin-bottom: 8px;"
)
_SMALL_STYLE = "margin: 2px 0; font-size: 13px; color: #6c757d; line-height: 1.5;"
_CARD_STYLE = "padding: 10px 0; border-top: 1px solid #f0f0f0;"
_CARD_TITLE_STYLE = "margin: 0 0 4px 0; line-height: 1.5;"
_VERSION_STYLE = "font-family: SFMono-Regular, Menlo, Consolas, monospace; font-size: 13px; color: #495057;"
_TAG_STYLE = (
    "display: inline-block; font-size: 11px; font-weight: 600; color: #ffffff; background-color: #dc3545; "
    "border-radius: 4px; padding: 1px 6px; margin-left: 6px;"
)
_LIST_STYLE = "margin: 2px 0; padding-left: 20px;"
_LINK_STYLE = "color: #4361ee;"


def advisor_sent_by() -> str:
    """The source line every advisor email ends with, naming the configured digest day."""
    day = _DAY_NAMES[get_settings().upgrade_advisor_digest_weekday]
    return sent_by("Upgrade Advisor", f"Weekly digest on {day}; security fixes and failed deploys are emailed at once.")


def _brief(text: str, limit: int) -> str:
    """The first sentence, cut to ``limit`` characters (on a word boundary, ending in "…") when longer."""
    first = _SENTENCE_END.split(" ".join(text.split()), maxsplit=1)[0]
    if len(first) <= limit:
        return first
    cut = first[: limit - 1]
    space = cut.rfind(" ")
    if space > limit // 2:
        cut = cut[:space]
    return cut.rstrip(" ,;:-—") + "…"


def _web_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in {"http", "https"} and bool(parts.hostname)


def label_links(links: list[str]) -> list[tuple[str, str]]:
    """``(label, url)`` for a review's links, at most ``MAX_LINKS``: "Release notes" (with the tag when there are
    several), "Migration guide", one "N advisories" for every GHSA link, "Issue #N", or the host name. Anything but an
    http(s) URL is dropped."""
    web = [u for u in links if _web_url(u)]
    releases = sum(1 for u in web if _RELEASE_TAG.search(urlsplit(u).path))
    advisories = [u for u in web if _GHSA.search(u)]
    out: list[tuple[str, str]] = []
    for url in web:
        path = urlsplit(url).path
        if _GHSA.search(url):
            if url != advisories[0]:
                continue
            match = _GITHUB_ADVISORY.match(url)
            count = len(advisories)
            target = match.group(1) if match and count > 1 else url
            out.append((f"{count} advisor{'ies' if count > 1 else 'y'}", target))
        elif tag := _RELEASE_TAG.search(path):
            out.append((f"Release notes ({tag.group(1)})" if releases > 1 else "Release notes", url))
        elif _MIGRATION.search(path):
            out.append(("Migration guide", url))
        elif issue := _ISSUE.search(path):
            out.append((f"Issue #{issue.group(1)}", url))
        else:
            host = urlsplit(url).hostname or url
            out.append((host.removeprefix("www."), url))
    return out[:MAX_LINKS]


def _versions(item: "ItemResult") -> str:
    return f"{item.running_version or 'unknown'} → {item.candidate_version or 'unknown'}"


def _waiting_text(item: "ItemResult", tz: ZoneInfo) -> str:
    if item.hold_kind == "too_new":
        if item.eligible_at is None:
            return "too new"
        day = item.eligible_at.astimezone(tz)
        return f"too new, eligible {day:%a} {day.day} {day:%b}"
    if item.hold_kind in _WAITING_TEXT:
        return _WAITING_TEXT[item.hold_kind]
    reason = item.hold_reason or (item.review.summary if item.review else "")
    return _brief(reason, SUMMARY_LIMIT) if reason else "held"


def _outcome(summary: "RunSummary", deploy: DeployRecord) -> tuple[str, str, list[str]]:
    """``(container, outcome in plain words, detail lines)``."""
    name = summary.outcome_containers.get(deploy.id, f"deploy {deploy.id}")
    warnings = [p[len(WARNING_PREFIX) :] for p in deploy.detail.split("; ") if p.startswith(WARNING_PREFIX)]
    if deploy.outcome == "ok":
        if warnings:
            return name, "upgraded, verified with warnings", [f"Warning: {w}" for w in warnings]
        return name, _OUTCOME_TEXT["ok"], []
    return name, _OUTCOME_TEXT.get(deploy.outcome, deploy.outcome), [deploy.detail] if deploy.detail else []


def _subject(summary: "RunSummary", approve: list["ItemResult"], decide: list["ItemResult"], errors: int) -> str:
    if summary.email_kind == "urgent" and (approve or decide):
        items = approve + decide
        if len(items) > 1:
            return f"Security fixes: {len(items)} upgrades need you"
        item = items[0]
        what = f"{item.container} {item.candidate_version}" if item.candidate_version else item.container
        ask = "is ready to approve" if item.verdict == "upgrade" else "needs your decision"
        return f"Security fix: {what} {ask}"
    parts = [
        f"{n} {label}"
        for n, label in ((len(approve), "to approve"), (len(decide), "to decide"), (errors, "couldn't be reviewed"))
        if n
    ]
    return f"Upgrades this week: {', '.join(parts) if parts else 'nothing to do'}"


class _Email:
    """Builds the plain-text and HTML parts side by side, so they keep the same structure and order."""

    def __init__(self, subject: str) -> None:
        self.text: list[str] = [subject, ""]
        self.html: list[str] = [
            f'<html><body style="{_BODY_STYLE}"><div style="{_CONTAINER_STYLE}">',
            f'<div style="{_HEADER_STYLE}">{html.escape(subject)}</div>',
        ]
        self.footnotes: list[str] = []

    def approve(self, url: str) -> None:
        self.text += [f"Review and approve: {url}", *AFTER_APPROVAL, ""]
        self.html.append(
            f'<div style="margin: 16px 0;"><a href="{html.escape(url, quote=True)}" style="{_BUTTON_STYLE}">'
            "Review and approve</a>"
            + "".join(f'<p style="{_SMALL_STYLE}">{html.escape(line)}</p>' for line in AFTER_APPROVAL)
            + "</div>"
        )

    def open_section(self, heading: str) -> None:
        self.text += [heading.upper(), ""]
        self.html.append(f'<div style="{_SECTION_STYLE}"><h2 style="{_H2_STYLE}">{html.escape(heading)}</h2>')

    def close_section(self) -> None:
        self.html.append("</div>")

    def card(self, item: "ItemResult") -> None:
        e = html.escape
        review = item.review
        tag_text = "  [Security fix]" if item.security else ""
        self.text.append(f"{item.container}  {_versions(item)}{tag_text}")
        tag_html = f'<span style="{_TAG_STYLE}">Security fix</span>' if item.security else ""
        self.html.append(
            f'<div style="{_CARD_STYLE}"><p style="{_CARD_TITLE_STYLE}"><strong>{e(item.container)}</strong> '
            f'<span style="{_VERSION_STYLE}">{e(_versions(item))}</span>{tag_html}</p>'
        )
        if review is not None:
            if review.summary:
                summary = _brief(review.summary, SUMMARY_LIMIT)
                self.text.append(f"  {summary}")
                self.html.append(f'<p style="{_BULLET_STYLE}">{e(summary)}</p>')
            risks = [_brief(r, RISK_LIMIT) for r in review.risks[:MAX_RISKS]]
            more = len(review.risks) - len(risks)
            if risks:
                self.text += ["  Risks:", *(f"  - {r}" for r in risks)]
                self.html.append(
                    f'<p style="{_BULLET_STYLE}">Risks:</p><ul style="{_LIST_STYLE}">'
                    + "".join(f'<li style="{_BULLET_STYLE}">{e(r)}</li>' for r in risks)
                    + "</ul>"
                )
            if more > 0:
                self.text.append(f"  +{more} more on the review page")
                self.html.append(f'<p style="{_SMALL_STYLE}">+{more} more on the review page</p>')
            links = label_links(review.links)
            if links:
                refs: list[str] = []
                for label, url in links:
                    self.footnotes.append(url)
                    refs.append(f"{label} [{len(self.footnotes)}]")
                self.text.append("  " + " · ".join(refs))
                self.html.append(
                    f'<p style="{_SMALL_STYLE}">'
                    + " · ".join(
                        f'<a href="{e(url, quote=True)}" style="{_LINK_STYLE}">{e(label)}</a>' for label, url in links
                    )
                    + "</p>"
                )
        self.text.append("")
        self.html.append("</div>")

    def lines(self, rows: list[tuple[str, str, list[str]]]) -> None:
        """One line per app (name padded to a column), with optional indented detail lines underneath."""
        width = max(len(name) for name, _, _ in rows) + 2
        e = html.escape
        for name, text, details in rows:
            self.text.append(f"{name.ljust(width)}{text}")
            self.text += [f"  {d}" for d in details]
            self.html.append(f'<p style="{_BULLET_STYLE}"><strong>{e(name)}</strong> {e(text)}</p>')
            self.html += [f'<p style="{_SMALL_STYLE}">{e(d)}</p>' for d in details]
        self.text.append("")

    def finish(self) -> tuple[str, str]:
        if self.footnotes:
            self.text += ["LINKS", "", *(f"[{n}] {url}" for n, url in enumerate(self.footnotes, 1)), ""]
        footer = advisor_sent_by()
        self.text += ["--", footer]
        self.html.append(f"{footer_html(footer)}</div></body></html>")
        return "\n".join(self.text) + "\n", "".join(self.html)


def render(summary: "RunSummary") -> tuple[str, str, str]:
    """Return ``(subject, plain text, html)`` for the email ``summary.email_kind`` names ("none", on a dry run,
    renders like a digest). Every interpolated value is HTML-escaped in the HTML part."""
    tz = ZoneInfo(get_settings().user_timezone)
    approve = [i for i in summary.items if i.verdict == "upgrade" and i.error is None]
    decide = [i for i in summary.items if i.verdict == "needs_you" and i.error is None]
    waiting = [i for i in summary.items if i.verdict == "hold" and i.error is None]
    errors = [i for i in summary.items if i.error is not None]
    subject = _subject(summary, approve, decide, len(errors))

    mail = _Email(subject)
    if summary.approve_url:
        mail.approve(summary.approve_url)
    for heading, cards in (("To approve", approve), ("To decide", decide)):
        if cards:
            mail.open_section(heading)
            for item in cards:
                mail.card(item)
            mail.close_section()
    sections: list[tuple[str, list[tuple[str, str, list[str]]]]] = [
        ("Couldn't review", [(i.container, i.error or "", []) for i in errors]),
        (RESULTS_HEADING, [_outcome(summary, d) for d in summary.outcomes]),
        ("Waiting", [(i.container, _waiting_text(i, tz), []) for i in waiting]),
    ]
    for heading, rows in sections:
        if rows:
            mail.open_section(heading)
            mail.lines(rows)
            mail.close_section()
    text, html_body = mail.finish()
    return subject, text, html_body


def render_abort(exc_type: str) -> tuple[str, str, str]:
    """Email for a run that could not start: the exception class only, never its text."""
    subject = f"Upgrade advisor could not run: {exc_type}"
    footer = advisor_sent_by()
    e = html.escape
    return (
        subject,
        f"{subject}\n\nSee the sre-agent logs for details.\n\n--\n{footer}\n",
        (
            f'<html><body style="{_BODY_STYLE}"><div style="{_CONTAINER_STYLE}">'
            f'<div style="{_HEADER_STYLE}">{e(subject)}</div>'
            f'<p style="{_BULLET_STYLE}">See the sre-agent logs for details.</p>'
            f"{footer_html(footer)}</div></body></html>"
        ),
    )


def footer_html(footer: str) -> str:
    """The source line as an HTML block, for other advisor emails (the failed-deploy email)."""
    return f'<div style="{_FOOTER_STYLE}">{html.escape(footer)}</div>'
