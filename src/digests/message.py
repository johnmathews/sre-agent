"""Compose the image digest push: one line per firing item, grouped by rule.

Pure functions. Limits follow Pushover's API: a title of at most 250 characters and a message of at most 1024. When
the body is too long, items are dropped from the end of a group (the least stale images first, then app updates) and
the group says how many more there are. The last line always says what sent the push.
"""

from dataclasses import dataclass

from src.digests.images import FiringImages, ImageItem
from src.provenance import sent_by

MAX_TITLE_CHARS = 250
MAX_MESSAGE_CHARS = 1024
MAX_LINE_CHARS = 120
MAX_LEFT_OUT_CHARS = 200
URL_TITLE = "Image Freshness"
DEFAULT_CRON = "0 10 * * 1,4"
_NOT_GRAFANA = "Grafana does not push these alerts itself."


def source_line(cron: str) -> str:
    """The last line of every push, never cut: it says what sent it, and when (in words for the default schedule,
    as the cron expression otherwise, so a changed ``IMAGE_DIGEST_CRON`` never makes the push lie)."""
    when = "Mondays and Thursdays at 10:00" if cron.split() == DEFAULT_CRON.split() else f"On the schedule {cron}"
    return sent_by("image digest", f"{when}; {_NOT_GRAFANA}")


SOURCE_LINE = source_line(DEFAULT_CRON)
BULLET = "• "


@dataclass(frozen=True)
class Push:
    """One Pushover message."""

    title: str
    message: str
    url: str | None
    url_title: str | None


@dataclass
class _Group:
    header: str | None
    lines: list[str]
    shown: int


def _clip(text: str, limit: int) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _where(item: ImageItem) -> str:
    name = item.container or item.image or "unnamed container"
    return f"{name} ({item.host})" if item.host else name


def _stale_line(item: ImageItem) -> str:
    days = f" {item.days_behind} days" if item.days_behind is not None else ""
    return _clip(BULLET + _where(item), MAX_LINE_CHARS - len(days)) + days


def _nanoclaw_line(item: ImageItem) -> str:
    if item.latest and item.installed:
        text = f"NanoClaw {item.latest} is out (agent runs {item.installed}): run /update-nanoclaw on agent"
    else:
        text = "NanoClaw update available: run /update-nanoclaw on agent"
    return _clip(text, MAX_LINE_CHARS)


def _stale_order(item: ImageItem) -> tuple[int, str]:
    """Oldest first; unknown ages after the known ones."""
    days = item.days_behind if item.days_behind is not None else -1
    return (-days, item.container or "")


def title(firing: FiringImages) -> str:
    """``Images: 9 behind, 1 update, NanoClaw 2026.11.0``, leaving out rules with nothing firing."""
    stale = sum(1 for i in firing.items if i.kind == "stale")
    updates = sum(1 for i in firing.items if i.kind == "update")
    nano = next((i for i in firing.items if i.kind == "nanoclaw"), None)
    parts: list[str] = []
    if stale:
        parts.append(f"{stale} behind")
    if updates:
        parts.append(f"{updates} update" + ("" if updates == 1 else "s"))
    if nano is not None:
        parts.append(f"NanoClaw {nano.latest}" if nano.latest else "NanoClaw update")
    return _clip("Images: " + (", ".join(parts) or "nothing firing"), MAX_TITLE_CHARS)


def _render(groups: list[_Group], tail: list[str]) -> str:
    lines: list[str] = []
    for group in groups:
        if not group.lines:
            continue
        if group.header:
            lines.append(group.header)
        lines += group.lines[: group.shown]
        hidden = len(group.lines) - group.shown
        if hidden:
            lines.append(f"+{hidden} more on the dashboard")
    return "\n".join(lines + tail)


def compose(firing: FiringImages, cron: str = DEFAULT_CRON, dashboard_url: str = "") -> Push:
    """The digest push for ``firing``. Items are dropped to fit Pushover's limit; the source line always stays."""
    source = source_line(cron)
    stale = sorted((i for i in firing.items if i.kind == "stale"), key=_stale_order)
    updates = sorted((i for i in firing.items if i.kind == "update"), key=lambda i: i.container or "")
    nanoclaw = [i for i in firing.items if i.kind == "nanoclaw"]
    groups = [
        _Group("Behind the registry (oldest first):", [_stale_line(i) for i in stale], len(stale)),
        _Group("Updates available:", [_clip(BULLET + _where(i), MAX_LINE_CHARS) for i in updates], len(updates)),
        _Group(None, [_nanoclaw_line(i) for i in nanoclaw], len(nanoclaw)),
    ]
    tail: list[str] = []
    if firing.left_out:
        tail.append(
            _clip("Left out (the Upgrade Advisor reviews them): " + ", ".join(firing.left_out), MAX_LEFT_OUT_CHARS)
        )
    if firing.missing_rules:
        tail.append(_clip("Not found in Grafana: " + ", ".join(firing.missing_rules), MAX_LEFT_OUT_CHARS))
    tail.append(source)

    body = _render(groups, tail)
    # Trim the least stale images first, then app updates, then NanoClaw, one line at a time.
    for group in groups:
        while len(body) > MAX_MESSAGE_CHARS and group.shown > 0:
            group.shown -= 1
            body = _render(groups, tail)
    if len(body) > MAX_MESSAGE_CHARS:  # only the fixed lines are left; keep the source line whole
        room = MAX_MESSAGE_CHARS - len(source) - 1
        body = body[: -len(source) - 1][:room] + "\n" + source
    if not dashboard_url:
        return Push(title=title(firing), message=body, url=None, url_title=None)
    return Push(title=title(firing), message=body, url=dashboard_url, url_title=URL_TITLE)


__all__ = [
    "DEFAULT_CRON",
    "MAX_MESSAGE_CHARS",
    "MAX_TITLE_CHARS",
    "SOURCE_LINE",
    "URL_TITLE",
    "Push",
    "compose",
    "source_line",
]
