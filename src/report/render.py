"""The weekly report's view model and its two renderings: email-safe HTML and plain text.

``build_view`` turns the collected ``ReportData`` into a ``ReportView``; ``render_html`` and ``render_text`` lay that
one model out, so the two bodies never disagree. The layout is option A of ``docs/mockups/261208-weekly-email/``:

1. Title (``N things need you`` / ``Nothing needs you``) and a meta line (report date and the period, local time).
2. Status board: one row per section below, each with a dot, green first and red last (John, 2026-12-08). Red = act
   on it, green = normal, grey = neutral or no data. The title already counts the "needs you" items, so the board
   has no row for them.
3. Needs you: at most three numbered items (written by Claude, or by fixed rules when Claude fails).
4. Image updates: the containers with a newer image, those to upgrade by hand one line per host, then the ones the
   Upgrade Advisor deploys itself with its verdict (``src/report/updates.py``).
5. Log errors: the top five services, each with a strip of its week (6-hour blocks, a divider before the last 24 h)
   and whether it is still happening (red when new, rising or constant) or has stopped. Without timelines (the
   range query failed) the rows keep W2's grey bars and the status reads "—".
6. Data storage: fresh or stale backups, then how full each disk is: the NAS pools, the Proxmox guest storage
   (``src/report/storage.py``) and the PBS datastores.
7. Claude cost: per app, grey bars, the total in the heading.
8. Site traffic: per site, grey bars, visitors and pages, the Cloudflare rows marked CF; one grey "No data" line
   when neither Loki nor Cloudflare returned anything.
9. Footer: the sent-by line.

Every number shown comes from the data; the LLM only writes the Needs you sentences. The HTML uses inline styles only
(Gmail drops ``<style>`` blocks and CSS variables) and escapes every value.

Contract for site traffic (``src/report/traffic.py`` fills it from the Traefik log, ``src/report/cloudflare.py``
adds the Cloudflare Web Analytics rows): pass a ``TrafficData`` to ``build_view``. Each ``TrafficSite`` is one row
(site name, distinct visitors, page loads, last week's visitors or ``None`` when the site is new, and the source:
``"traefik"`` or ``"cloudflare"``). A Cloudflare row's ``visitors`` are visits (Cloudflare has no visitor count); its
rows come after the Traefik ones, marked ``CF``, and ``estimated``/``last_week_estimated`` (a sampled day) make its
figures read "about". ``total_visitors`` and ``total_visitors_last_week`` are Traefik's and alone feed the status
board. ``total_visitors_last_week`` is ``None`` when there is no comparison (last week's query failed), and shows
in the heading otherwise. Every count includes the home connection. The referrers, the home split and the countries
are collected and archived but not shown (John, 2026-12-08: they did not lead to a decision). ``cloudflare`` says
whether the Cloudflare rows were read;
"not_configured" and "failed" add one muted line. ``traefik_ok`` is False when only the Cloudflare rows are here (Loki
failed). Traffic is never red or green: its dot stays grey.
"""

import html
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo

from src.provenance import sent_by

if TYPE_CHECKING:  # generator imports this module; its types are only needed for annotations
    from src.report.generator import AlertSummaryData, BackupHealthData, CostData, LokiErrorSummary, ReportData
    from src.report.hardware import PowerData, SpindownData
    from src.report.storage import StorageData
    from src.report.updates import ImageUpdate, ImageUpdatesData

REPORT_SENT_BY = sent_by("weekly reliability report")

# Grafana rules that only say a newer image exists. The Image updates section covers them (from the exporter, not
# these alerts), so the report never lists them as faults (evaluation F2).
IMAGE_UPDATE_RULES: frozenset[str] = frozenset({"Container image stale", "App update available"})

MAX_NEEDS_YOU = 3
# A component below this availability is "degraded" for the LLM; 99.996% is not (evaluation F5).
DEGRADED_AVAILABILITY = 0.9995
# A component below the availability SLO (99.5%) becomes a rule-based "needs you" item.
NEEDS_YOU_AVAILABILITY = 0.995
# Log errors turn red when the week's total rose by more than this share, or a new source appeared.
ERRORS_RISE_ALARM = 0.25
# A service with no errors last week counts as a new source from this many errors on; below it is noise.
NEW_SOURCE_MIN_ERRORS = 10
TOP_ERROR_SERVICES = 5

# Is a log-error source still happening? John's rules (2026-12-08, mockup question 2: "As proposed"), on each service's
# hourly timeline (one Loki range query, src/report/generator.py):
# - stopped: no error in any hour that overlaps the last STOPPED_AFTER_HOURS (green, with when it was last seen);
# - still happening, red when new (none last week, at least NEW_SOURCE_MIN_ERRORS), up more than RISING_SHARE on last
#   week, or constant: errors in at least CONSTANT_SHARE of the hours since first seen, first seen at least
#   CONSTANT_MIN_HOURS before the end;
# - still happening, grey otherwise: its usual level.
# Only red services can become "needs you" items, and the board's Log errors row counts them.
STOPPED_AFTER_HOURS = 24
RISING_SHARE = 0.50
CONSTANT_SHARE = 0.75
CONSTANT_MIN_HOURS = 6
# The strip: one cell per STRIP_BLOCK_HOURS (28 for a week), a grey ramp scaled to the service's own peak (white =
# none), a divider before the last STRIP_RECENT_BLOCKS cells (the last 24 h) and a faint line between days.
STRIP_BLOCK_HOURS = 6
STRIP_RECENT_BLOCKS = 4
STRIP_GREYS = ("#ffffff", "#e4e7ec", "#c0c5ce", "#8a93a3", "#475467", "#1d2939")
# Data storage turns red when a disk (a NAS pool, the Proxmox guest storage or a PBS datastore) is fuller than this.
DISK_FULL_PERCENT = 85.0
DATASTORE_FULL_PERCENT = DISK_FULL_PERCENT
# Apps that spent less than half a cent are left out of the cost list.
MIN_APP_COST_USD = 0.005

Status = Literal["act", "ok", "none"]
LogState = Literal["red", "grey", "stopped"]
Tone = Literal["plain", "bad", "good", "muted"]
NeedsYouSource = Literal["claude", "rules"]
# Cloudflare Web Analytics this week: rows read, not configured, or the API failed (src/report/cloudflare.py).
CloudflareState = Literal["ok", "not_configured", "failed"]

_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_TYPE_NAMES = {"ct": ("container", "containers"), "vm": ("VM", "VMs"), "host": ("host", "hosts")}
_TRAFFIC_NOTE = "Counted from the Traefik log, your home connection included."
_WHERE_MARK = {"NAS": "NAS", "Proxmox": "Proxmox", "PBS": "PBS"}
_VERSION_RE = re.compile(r"\d+(?:\.\d+)?")
_TRAFFIC_NOTE_NO_TRAEFIK = "No Traefik numbers: Loki did not answer or is not configured."
# The mark on a Cloudflare row, and the sentence that explains it (only when such a row is shown).
CLOUDFLARE_MARK = "CF"
_TRAFFIC_NOTE_CLOUDFLARE = (
    f"{CLOUDFLARE_MARK}: counted by Cloudflare Web Analytics, in visits, not visitors. It misses ad blockers and never "
    "counts the household (AdGuard blocks its beacon)."
)
_CLOUDFLARE_LINE: dict[str, str] = {
    "not_configured": "Cloudflare Web Analytics not configured.",
    "failed": "Cloudflare Web Analytics could not be read; its sites are left out this week.",
}
_RULES_NOTE = "Claude could not write this list; it comes from fixed rules."
_NO_DATA = {
    "errors": "No data: Loki did not answer or is not configured.",
    "storage": "No data: PBS, TrueNAS and Proxmox did not answer or are not configured.",
    "updates": "No data: Prometheus did not answer.",
    "cost": "No data: Prometheus did not answer.",
    "traffic": "No data: Loki did not answer or is not configured.",
    "spindowns": "No data: Prometheus did not answer.",
    "power": "No data: Prometheus has no reading for the power sensor.",
}

# Disk spindowns are coloured as Grafana's "Total Spindowns" table colours them: continuous green-yellow-red from 0
# to 20 a day (its 1-day column runs 0-20, its 7-day column 0-140).
SPINDOWN_SCALE_PER_DAY = 20.0
_GR_YL_RD = ((0x73, 0xBF, 0x69), (0xFA, 0xDE, 0x2A), (0xF2, 0x49, 0x5C))  # Grafana green, yellow, red
# Power is coloured as Grafana's "Tech Shelf Power" thresholds: dark green below 73 W, light green to 76 W, yellow to
# 80 W, and no colour from 80 W (Grafana's "transparent"). (from watts, background, text colour)
POWER_STEPS: tuple[tuple[float, str, str], ...] = (
    (0.0, "#37872d", "#ffffff"),
    (73.0, "#96d98d", "#101828"),
    (76.0, "#fade2a", "#101828"),
    (80.0, "", ""),
)


# ---------------------------------------------------------------------------
# Inputs: the "needs you" items and the traffic contract
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NeedsYouItem:
    """One thing John should act on: what is wrong, and what to do."""

    title: str
    action: str


@dataclass(frozen=True)
class TrafficSite:
    """One site's week: distinct visitors, page loads, last week's visitors (``None`` = new) and its source."""

    site: str
    visitors: int
    page_loads: int
    visitors_last_week: int | None
    source: Literal["traefik", "cloudflare"]
    estimated: bool = False
    last_week_estimated: bool = False
    home_visitors: int | None = None  # of ``visitors``, how many were home; None = not told apart


@dataclass(frozen=True)
class CountryCount:
    """Outside visitors (distinct IPs) from one country; ``country`` is a name or ``countries.UNKNOWN``."""

    country: str
    visitors: int


@dataclass(frozen=True)
class Referrer:
    host: str
    count: int


@dataclass(frozen=True)
class TrafficData:
    """What a traffic collector hands to ``build_view`` (see the module docstring)."""

    sites: Sequence[TrafficSite]
    total_visitors: int
    total_visitors_last_week: int | None
    referrers: Sequence[Referrer]
    cloudflare: CloudflareState = "not_configured"
    traefik_ok: bool = True
    home_configured: bool = False
    home_visitors: int | None = None
    countries: Sequence[CountryCount] | None = None


# ---------------------------------------------------------------------------
# The view model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Part:
    """A piece of text with a tone; a line is a tuple of parts joined by `` · ``."""

    text: str
    tone: Tone = "plain"
    bold: bool = False


Line = tuple[Part, ...]


@dataclass(frozen=True)
class BoardRow:
    label: str
    status: Status
    parts: Line


@dataclass(frozen=True)
class ErrorRow:
    service: str
    count: str
    bar: int  # percent of the largest row, 1-100; drawn only when there is no strip
    strip: tuple[int, ...] | None  # grey levels 0-5 per 6-hour block, oldest first; None without a timeline
    status: Part | None  # the HTML status cell; None = no status ("—")
    status_text: str | None  # the same status for the plain-text body


@dataclass(frozen=True)
class ErrorsView:
    total: int
    previous_total: int | None
    rows: tuple[ErrorRow, ...]


@dataclass(frozen=True)
class DiskRow:
    name: str  # "tank", "local-zfs", "pbs"
    where: str  # the small mark after the name: "NAS", "Proxmox", "PBS"
    size: str  # "8.4 of 14.6 TB"
    percent: int  # 0-100, also the bar's width
    full: bool  # above DISK_FULL_PERCENT: red


@dataclass(frozen=True)
class StorageView:
    backups: tuple[Line, ...]  # the backup lines; empty when PBS gave no data
    disks: tuple[DiskRow, ...]
    note: str | None  # a source that did not answer, muted


UpdateKind = Literal["minor", "major", "unknown"]


@dataclass(frozen=True)
class UpdatePill:
    name: str  # the container
    kind: UpdateKind = "unknown"  # green, orange, white (John, 2026-12-08)
    versions: str | None = None  # "2.6 → 3.1", only when the major version changes
    note: str | None = None  # the advisor's verdict: "held: too new"
    waiting: bool = False  # the advisor waits for John: red


@dataclass(frozen=True)
class UpdateGroup:
    host: str  # "media vm"
    command: str | None  # "make media-stack-upgrade"; None when REPORT_UPGRADE_COMMANDS names none
    pills: tuple[UpdatePill, ...]


@dataclass(frozen=True)
class UpdatesView:
    total: int
    by_hand: tuple[UpdateGroup, ...]  # by host, then by command, the ones without a command last
    by_hand_count: int
    advisor: tuple[UpdatePill, ...]  # the containers the advisor deploys itself, with its verdict
    note: str | None  # the advisor store could not be read, muted


@dataclass(frozen=True)
class SpindownRow:
    name: str  # the pool, "tank"
    per_day: str  # "4.3"
    colour: str  # the cell's background, Grafana's green-yellow-red


@dataclass(frozen=True)
class SpindownView:
    rows: tuple[SpindownRow, ...]


@dataclass(frozen=True)
class PowerView:
    source: str  # "tech shelf", from the sensor's name
    average: str  # "77.4 W"
    background: str  # Grafana's threshold colour; "" above the top step
    ink: str


@dataclass(frozen=True)
class CostRow:
    app: str
    usd: str
    bar: int


@dataclass(frozen=True)
class CostView:
    total: str
    rows: tuple[CostRow, ...]
    footnote: str


@dataclass(frozen=True)
class TrafficRow:
    site: str
    visitors: str
    page_loads: str
    bar: int
    cloudflare: bool = False  # visits, not visitors, and marked CLOUDFLARE_MARK


@dataclass(frozen=True)
class TrafficView:
    heading_note: str
    rows: tuple[TrafficRow, ...]
    note: str
    cloudflare_line: str | None = None  # "not configured" or "could not be read", muted


@dataclass(frozen=True)
class ReportView:
    title: str
    subject: str
    meta: str
    board: tuple[BoardRow, ...]
    needs_you: tuple[NeedsYouItem, ...]
    needs_you_note: str | None
    updates: UpdatesView | None
    errors: ErrorsView | None
    storage: StorageView | None
    spindowns: SpindownView | None
    power: PowerView | None
    cost: CostView | None
    traffic: TrafficView | None
    footer: tuple[str, ...]


# ---------------------------------------------------------------------------
# Helpers shared with the generator
# ---------------------------------------------------------------------------


def finite(value: object) -> float | None:
    """The value as a float, or None when it is missing, not a number, NaN or infinite (evaluation F3)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def split_alerts(alerts: "AlertSummaryData | None") -> tuple[int, list[str]]:
    """(number of image-update alerts, names of the other firing alerts, in order)."""
    if alerts is None:
        return 0, []
    names = alerts["active_alert_names"]
    image = sum(1 for name in names if name in IMAGE_UPDATE_RULES)
    return image, [name for name in names if name not in IMAGE_UPDATE_RULES]


def new_error_sources(loki: "LokiErrorSummary | None") -> list[tuple[str, int]]:
    """Services with no errors last week and at least ``NEW_SOURCE_MIN_ERRORS`` this week, largest first.

    Empty when last week's per-service counts are unknown.
    """
    if loki is None:
        return []
    previous = loki.get("previous_errors_by_service")
    if previous is None:
        return []
    found = [
        (service, count)
        for service, count in loki["errors_by_service"].items()
        if previous.get(service, 0) == 0 and count >= NEW_SOURCE_MIN_ERRORS
    ]
    return sorted(found, key=lambda item: item[1], reverse=True)


@dataclass(frozen=True)
class LogStatus:
    """Whether one service's errors are still happening, by John's rules (``log_status``)."""

    state: LogState
    reason: str | None  # red: "new", "up 131%" or "constant"; grey: "usual level", or None when last week is unknown
    first_seen: datetime  # the start of the first hour with an error (UTC)
    last_seen: datetime  # the start of the last hour with an error (UTC)


def _ceil_hour(moment: datetime) -> datetime:
    moment = moment.astimezone(UTC)
    floor = moment.replace(minute=0, second=0, microsecond=0)
    return floor if floor == moment else floor + timedelta(hours=1)


def timeline_hour_end(end: datetime, hours: int, index: int) -> datetime:
    """When hour *index* of an hourly timeline of *hours* hours, queried up to *end*, ends.

    Loki stamps each point of an hourly range query at the END of its hour, on the clock hour (it aligns the steps), so
    the timeline's last hour is the one *end* falls in: it ends at *end* rounded up to the hour.
    """
    return _ceil_hour(end) - timedelta(hours=hours - 1 - index)


def timeline_index(stamp: float, end: datetime, hours: int) -> int | None:
    """The hour a Loki point stamped *stamp* (Unix seconds) counts in, or None when it is outside the timeline.

    Works for stamps on the clock hour (Loki's aligned steps) and for stamps at ``end``, ``end - 1h``, ... (a Loki that
    does not align): a point covers the hour before its stamp, which ends in hour ``ceil(...)``.
    """
    first_end = timeline_hour_end(end, hours, 0).timestamp()
    index = math.ceil((stamp - first_end) / 3600 - 1e-9)
    return index if 0 <= index < hours else None


def log_status(count: int, previous: int | None, hourly: Sequence[int], end: datetime) -> LogStatus | None:
    """One service's status by John's rules (the constants above). None when its timeline holds no error.

    *count* is the week's total, *previous* last week's (None when unknown, 0 when it logged none), *hourly* the
    timeline, oldest hour first, and *end* the end of the report period.
    """
    active = [index for index, n in enumerate(hourly) if n > 0]
    if not active:
        return None
    hours = len(hourly)
    first, last = active[0], active[-1]
    first_seen = timeline_hour_end(end, hours, first) - timedelta(hours=1)
    last_end = timeline_hour_end(end, hours, last)
    last_seen = last_end - timedelta(hours=1)
    if last_end <= end - timedelta(hours=STOPPED_AFTER_HOURS):
        return LogStatus("stopped", None, first_seen, last_seen)
    if previous == 0 and count >= NEW_SOURCE_MIN_ERRORS:
        return LogStatus("red", "new", first_seen, last_seen)
    if previous and count > previous * (1 + RISING_SHARE):
        return LogStatus("red", f"up {(count - previous) / previous:.0%}", first_seen, last_seen)
    since_first = hours - first
    if first_seen <= end - timedelta(hours=CONSTANT_MIN_HOURS) and len(active) >= CONSTANT_SHARE * since_first:
        return LogStatus("red", "constant", first_seen, last_seen)
    return LogStatus("grey", "usual level" if previous else None, first_seen, last_seen)


def has_timelines(loki: "LokiErrorSummary | None") -> bool:
    """True when the range query answered, so the services it covered have a status and a strip."""
    return loki is not None and "timelines" in loki and "timeline_end" in loki


def log_statuses(loki: "LokiErrorSummary | None") -> dict[str, LogStatus]:
    """The status of every service with a timeline (the table's top five and new sources); empty without timelines."""
    if loki is None or not has_timelines(loki):
        return {}
    end = datetime.fromisoformat(loki["timeline_end"])
    previous = loki.get("previous_errors_by_service")
    by_service = loki["errors_by_service"]
    statuses: dict[str, LogStatus] = {}
    for service, hourly in loki["timelines"].items():
        before = None if previous is None else previous.get(service, 0)
        status = log_status(by_service.get(service, sum(hourly)), before, hourly, end)
        if status is not None:
            statuses[service] = status
    return statuses


def strip_levels(hourly: Sequence[int], block_hours: int = STRIP_BLOCK_HOURS) -> tuple[int, ...]:
    """The strip's cells: errors per block of *block_hours*, counted back from the end, as grey levels 0-5.

    0 = no error; 1-5 scale with the block's share of the service's own busiest block, so the darkest cell is its peak.
    """
    head = len(hourly) % block_hours
    blocks = [sum(hourly[:head])] if head else []
    blocks += [sum(hourly[i : i + block_hours]) for i in range(head, len(hourly), block_hours)]
    peak = max(blocks, default=0) or 1
    return tuple(0 if n == 0 else 1 + min(4, int(4 * n / peak)) for n in blocks)


def needs_you_count_text(count: int) -> str:
    """``Nothing needs you``, ``1 thing``, ``2 things``: the title and the subject (John, 2026-12-08)."""
    if count == 0:
        return "Nothing needs you"
    return "1 thing" if count == 1 else f"{count} things"


def _plural(count: int, one: str, many: str) -> str:
    return f"{count:,} {one if count == 1 else many}"


def _bar(value: float, largest: float) -> int:
    if largest <= 0:
        return 1
    return max(1, min(100, round(value / largest * 100)))


def _usd(value: float) -> str:
    return f"${value:,.2f}"


def _threshold(value: float) -> str:
    return f"${value:,.0f}" if float(value).is_integer() else f"${value:,.2f}"


def _day(moment: datetime, with_month: bool = True) -> str:
    text = f"{_WEEKDAYS[moment.weekday()]} {moment.day}"
    return f"{text} {_MONTHS[moment.month - 1]}" if with_month else text


def _size(num_bytes: int) -> tuple[str, str]:
    """(number, unit) in decimal units, as PBS shows them: ``("489", "GB")``, ``("1.2", "TB")``."""
    gigabytes = num_bytes / 10**9
    if gigabytes >= 1000:
        return f"{gigabytes / 1000:.1f}", "TB"
    return f"{gigabytes:.0f}", "GB"


def _used_of_total(used: int, total: int) -> str:
    """``489 of 983 GB``, or ``983 GB of 1.2 TB`` when the units differ."""
    (used_n, used_u), (total_n, total_u) = _size(used), _size(total)
    used_text = used_n if used_u == total_u else f"{used_n} {used_u}"
    return f"{used_text} of {total_n} {total_u}"


# ---------------------------------------------------------------------------
# build_view
# ---------------------------------------------------------------------------


def _end_sentence(title: str) -> str:
    """Close a title with a full stop unless it already ends in punctuation, so the action reads as a new sentence."""
    title = title.strip()
    return title if not title or title[-1] in ".!?:" else f"{title}."


def build_view(
    data: "ReportData",
    *,
    timezone: str,
    cost_warn_usd: float,
    traffic: TrafficData | None = None,
) -> ReportView:
    """Build the one view model both renderers lay out. Pure: no I/O, no settings."""
    generated = datetime.fromisoformat(data["generated_at"]).astimezone(ZoneInfo(timezone))
    start = generated - timedelta(days=data["lookback_days"])
    same_month = (start.year, start.month) == (generated.year, generated.month)
    meta = f"Weekly SRE report · {_day(generated)} · covers {_day(start, not same_month)} – {_day(generated)}"

    needs_you = tuple(
        NeedsYouItem(title=_end_sentence(i["title"]), action=i["action"]) for i in data.get("needs_you", [])
    )
    title = needs_you_count_text(len(needs_you))
    week = generated.isocalendar().week
    subject = f"Week {week}: {title[0].lower()}{title[1:]}" if not needs_you else f"Week {week}: {title}"

    loki = data.get("loki_errors")
    backup = data.get("backup_health")
    storage = data.get("storage")
    updates = data.get("image_updates")
    cost = data.get("cost")

    statuses = log_statuses(loki)
    rows = (
        _updates_row(updates),
        _errors_row(loki, statuses),
        _storage_row(backup, storage),
        _cost_row(cost, cost_warn_usd),
        _traffic_row(traffic),
    )
    # Green first, grey next, red last (John, 2026-12-08); a stable sort keeps the section order within each colour.
    board = tuple(sorted(rows, key=lambda row: _BOARD_ORDER[row.status]))

    return ReportView(
        title=title,
        subject=subject,
        meta=meta,
        board=board,
        needs_you=needs_you,
        needs_you_note=_RULES_NOTE if data.get("needs_you_source") == "rules" else None,
        updates=_updates_view(updates),
        errors=_errors_view(loki, statuses),
        storage=_storage_view(backup, storage, generated),
        spindowns=_spindown_view(data.get("spindowns")),
        power=_power_view(data.get("power")),
        cost=_cost_view(cost),
        traffic=_traffic_view(traffic),
        footer=(REPORT_SENT_BY,),
    )


_BOARD_ORDER: dict[Status, int] = {"ok": 0, "none": 1, "act": 2}


def _waiting(updates: "ImageUpdatesData") -> list["ImageUpdate"]:
    """The outdated containers whose advisor verdict waits for John."""
    return [u for u in updates["updates"] if u["advisor"] == "needs_you"]


def _updates_row(updates: "ImageUpdatesData | None") -> BoardRow:
    if updates is None:
        return BoardRow("Image updates", "none", (Part("no data", "muted"),))
    total = len(updates["updates"])
    if total == 0:
        return BoardRow("Image updates", "ok", (Part("every image up to date", "good"),))
    by_hand = sum(1 for u in updates["updates"] if u["advisor"] is None)
    parts = [Part(_plural(total, "newer image", "newer images"))]
    waiting = _waiting(updates)
    if waiting:
        parts.append(Part(f"{len(waiting)} waiting for your approval", "bad", bold=True))
    if by_hand:
        parts.append(Part(f"{by_hand} to upgrade by hand"))
    return BoardRow("Image updates", "act" if waiting else "none", tuple(parts))


def _top_errors(loki: "LokiErrorSummary") -> list[tuple[str, int]]:
    """Every service by error count, largest first."""
    return sorted(loki["errors_by_service"].items(), key=lambda item: item[1], reverse=True)


def _errors_row(loki: "LokiErrorSummary | None", statuses: dict[str, LogStatus]) -> BoardRow:
    if loki is None:
        return BoardRow("Log errors", "none", (Part("no data", "muted"),))
    total = loki["total_errors"]
    if has_timelines(loki):
        # Every rated service: the top five and the new sources the range query also covered, the same set the
        # needs-you rules draw from, so the board never says "none" while an item below names one.
        red = sum(1 for status in statuses.values() if status.state == "red")
        unresolved = sum(1 for status in statuses.values() if status.state != "stopped")
        if red:
            return BoardRow(
                "Log errors", "act", (Part(f"{total:,}"), Part(f"{unresolved} unresolved", "bad", bold=True))
            )
        if unresolved:
            return BoardRow(
                "Log errors",
                "none",
                (
                    Part(f"{total:,}"),
                    Part(f"{unresolved} unresolved, at {'its' if unresolved == 1 else 'their'} usual level", "muted"),
                ),
            )
        return BoardRow("Log errors", "ok", (Part(f"{total:,}"), Part("all resolved", "good")))
    # No timelines (the range query failed): W2's week-on-week row.
    previous = loki.get("previous_total_errors")
    parts = [Part(f"{total:,}")]
    act = False
    if previous is None:
        parts.append(Part("no comparison with last week", "muted"))
    elif previous == 0:
        if total > 0:
            parts.append(Part("up from 0", "bad"))
            act = True
        else:
            parts.append(Part("same as last week", "muted"))
    else:
        change = (total - previous) / previous
        if total > previous:
            parts.append(Part(f"up {change:.0%}", "bad"))
            act = change > ERRORS_RISE_ALARM
        elif total < previous:
            parts.append(Part(f"down {-change:.0%}", "good"))
        else:
            parts.append(Part("same as last week", "muted"))
    new = new_error_sources(loki)
    if new:
        parts.append(Part(_plural(len(new), "new source", "new sources"), "bad", bold=True))
        act = True
    return BoardRow("Log errors", "act" if act else "ok", tuple(parts))


def _fullest(backup: "BackupHealthData | None", storage: "StorageData | None") -> tuple[str, float] | None:
    """(name, percent) of the fullest disk: a NAS pool, the Proxmox guest storage or a PBS datastore."""
    disks = [
        (f"{d['name']} ({d['where']})", finite(d["usage_percent"]) or 0.0) for d in (storage or {"disks": []})["disks"]
    ]
    if backup is not None:
        disks += [(f"{d['store']} (PBS)", finite(d["usage_percent"]) or 0.0) for d in backup["datastores"]]
    return max(disks, key=lambda d: d[1], default=None)


def _storage_row(backup: "BackupHealthData | None", storage: "StorageData | None") -> BoardRow:
    if backup is None and storage is None:
        return BoardRow("Data storage", "none", (Part("no data", "muted"),))
    parts: list[Part] = []
    stale = 0
    if backup is not None:
        groups = backup["backups"]
        stale = sum(1 for g in groups if g["stale"])
        if not groups:
            parts.append(Part("no backup groups found", "bad", bold=True))
        elif stale:
            parts.append(Part(f"{stale} of {len(groups)} backups stale", "bad", bold=True))
        else:
            parts.append(Part(f"{len(groups)} of {len(groups)} backups fresh", "good"))
    fullest = _fullest(backup, storage)
    full = fullest is not None and fullest[1] > DISK_FULL_PERCENT
    if fullest is not None:
        text = f"fullest: {fullest[0]} {fullest[1]:.0f}%"
        parts.append(Part(text, "bad", bold=True) if full else Part(text, "plain" if stale else "good"))
    act = full or stale > 0 or (backup is not None and not backup["backups"])
    return BoardRow("Data storage", "act" if act else "ok", tuple(parts))


def _cost_row(cost: "CostData | None", warn_usd: float) -> BoardRow:
    if cost is None:
        return BoardRow("Claude cost", "none", (Part("no data", "muted"),))
    total = finite(cost["estimated_cost_usd"]) or 0.0
    over = total > warn_usd
    parts = [
        Part(f"{_usd(total)} this week"),
        Part(f"above the {_threshold(warn_usd)} weekly threshold", "bad", bold=True)
        if over
        else Part(f"below the {_threshold(warn_usd)} weekly threshold", "good"),
    ]
    parts += [Part(f"{source}: no data", "muted") for source in cost.get("missing", [])]
    return BoardRow("Claude cost", "act" if over else "ok", tuple(parts))


def _traffic_row(traffic: TrafficData | None) -> BoardRow:
    """Traefik's numbers only: Cloudflare counts visits, another unit, and its rows are in the section below."""
    if traffic is None or not traffic.traefik_ok:
        return BoardRow("Site traffic", "none", (Part("no data", "muted"),))
    parts = [Part(_plural(traffic.total_visitors, "visitor", "visitors"))]
    busiest = max((s for s in traffic.sites if s.source == "traefik"), key=lambda s: s.visitors, default=None)
    if busiest is not None and busiest.visitors > 0:
        parts.append(Part(f"busiest: {busiest.site}", "muted"))
    return BoardRow("Site traffic", "none", tuple(parts))


def _status_cells(status: LogStatus | None) -> tuple[Part | None, str | None]:
    """(the HTML status cell, the plain-text status) for one row."""
    if status is None:
        return None, None
    # Resolved or unresolved: whether to look into it, the one decision the section leads to (John, 2026-12-08).
    # Resolved = no error in the last STOPPED_AFTER_HOURS. Red still marks the unresolved ones that are new, rising
    # or constant; grey the ones at their usual level.
    if status.state == "stopped":
        return Part("Resolved", "good"), "resolved"
    if status.state == "red":
        return Part("Unresolved", "bad", bold=True), "unresolved"
    return Part("Unresolved", "muted"), "unresolved"


def _errors_view(loki: "LokiErrorSummary | None", statuses: dict[str, LogStatus]) -> ErrorsView | None:
    if loki is None:
        return None
    timelines = loki.get("timelines") if has_timelines(loki) else None
    ranked = _top_errors(loki)
    shown = ranked[:TOP_ERROR_SERVICES]
    largest = shown[0][1] if shown else 0
    rows: list[ErrorRow] = []
    for service, count in shown:
        hourly = timelines.get(service) if timelines is not None else None
        status, status_text = _status_cells(statuses.get(service))
        rows.append(
            ErrorRow(
                service=service,
                count=f"{count:,}",
                bar=_bar(count, largest),
                strip=strip_levels(hourly) if hourly is not None else None,
                status=status,
                status_text=status_text,
            )
        )

    return ErrorsView(total=loki["total_errors"], previous_total=loki.get("previous_total_errors"), rows=tuple(rows))


def _backup_lines(backup: "BackupHealthData", now: datetime) -> list[Line]:
    groups = backup["backups"]
    stale = [g for g in groups if g["stale"]]
    if not groups:
        return [(Part("No backup groups found.", "bad", bold=True),)]
    if not stale:
        kinds: dict[str, int] = {}
        for group in groups:
            kinds[group["backup_type"]] = kinds.get(group["backup_type"], 0) + 1
        described = ", ".join(
            _plural(count, *_TYPE_NAMES.get(kind, (kind, kind))) for kind, count in sorted(kinds.items())
        )
        return [(Part(f"All {len(groups)} backups fresh", "good", bold=True), Part(f" ({described})."))]
    now_ts = now.timestamp()
    ages = []
    for group in sorted(stale, key=lambda g: g["last_backup_ts"]):
        name = f"{group['backup_type']}/{group['backup_id']}"
        if group["last_backup_ts"] > 0:
            ages.append(f"{name} (last {(now_ts - group['last_backup_ts']) / 3600:.0f} h ago)")
        else:
            ages.append(f"{name} (no backup yet)")
    return [
        (Part(f"{len(groups) - len(stale)} of {len(groups)} backups fresh."),),
        (Part("Stale: ", "bad", bold=True), Part(", ".join(ages) + ".", "bad")),
    ]


def _disk_row(name: str, where: str, used: int, total: int, percent: float) -> DiskRow:
    return DiskRow(
        name=name,
        where=_WHERE_MARK.get(where, where),
        size=_used_of_total(used, total),
        percent=max(0, min(100, round(percent))),
        full=percent > DISK_FULL_PERCENT,
    )


def _storage_view(
    backup: "BackupHealthData | None", storage: "StorageData | None", now: datetime
) -> StorageView | None:
    """Backups first, then the disks, fullest first: the NAS pools, the Proxmox guest storage, the PBS datastores."""
    if backup is None and storage is None:
        return None
    disks: list[DiskRow] = []
    if storage is not None:
        disks += [
            _disk_row(d["name"], d["where"], d["used_bytes"], d["total_bytes"], finite(d["usage_percent"]) or 0.0)
            for d in storage["disks"]
        ]
    if backup is not None:
        disks += [
            _disk_row(d["store"], "PBS", d["used_bytes"], d["total_bytes"], finite(d["usage_percent"]) or 0.0)
            for d in backup["datastores"]
        ]
    missing = [*storage.get("missing", [])] if storage is not None else []
    if backup is None:
        missing.append("PBS")
    if storage is None:
        missing.append("TrueNAS and Proxmox")
    note = f"No data from {' or '.join(missing)}." if missing else None
    # Fullest first (John, 2026-12-08); a stable sort keeps NAS, Proxmox, PBS order on a tie.
    disks.sort(key=lambda disk: -disk.percent)
    return StorageView(
        backups=tuple(_backup_lines(backup, now)) if backup is not None else (),
        disks=tuple(disks),
        note=note,
    )


def _short_version(version: str) -> str | None:
    """``6.4.4.10685-ls323`` -> ``6.4``; None when there is no number."""
    found = _VERSION_RE.search(version or "")
    return found.group(0) if found else None


def update_kind(current: str, available: str) -> UpdateKind:
    """Major when the major version changes; minor when it does not, or the tag is the same (a rebuild of
    ``latest``, ``24.04``); unknown when a version is missing or not a number."""
    old, new = _short_version(current), _short_version(available)
    if old and new:
        return "major" if old.split(".")[0] != new.split(".")[0] else "minor"
    if current == available and any(ch.isalnum() for ch in current):
        return "minor"
    return "unknown"


def _versions(update: "ImageUpdate") -> str | None:
    """``2.6 → 3.1`` when the major version changes, else None."""
    old, new = _short_version(update["current"]), _short_version(update["available"])
    if old and new and old.split(".")[0] != new.split(".")[0]:
        return f"{old} → {new}"
    return None


def _pill_text(pill: UpdatePill) -> str:
    """The plain-text form: ``prowlarr (2.6 → 3.1)``, ``dozzle (held: too new)``."""
    extra = [part for part in (pill.versions and f"{pill.versions}, major", pill.note) if part]
    return f"{pill.name} ({', '.join(extra)})" if extra else pill.name


_ADVISOR_WORDS = {"upgrade": "upgrade approved", "needs_you": "waiting for you"}
_ADVISOR_UNREAD = "The Upgrade Advisor's store could not be read, so every image is listed under by hand."


def _updates_view(updates: "ImageUpdatesData | None") -> UpdatesView | None:
    if updates is None:
        return None
    hosts: dict[str, dict[str | None, list[UpdatePill]]] = {}
    advisor: list[UpdatePill] = []
    by_hand_count = 0
    for update in updates["updates"]:
        verdict = update["advisor"]
        kind = update_kind(update["current"], update["available"])
        if verdict is None:
            by_hand_count += 1
            groups = hosts.setdefault(update["host"], {})
            pill = UpdatePill(update["container"], kind, _versions(update))
            groups.setdefault(update.get("command"), []).append(pill)
            continue
        word = (
            f"held: {update['reason']}"
            if verdict == "hold" and update["reason"]
            else _ADVISOR_WORDS.get(verdict, "held")
        )
        advisor.append(UpdatePill(update["container"], kind, _versions(update), word, waiting=verdict == "needs_you"))
    by_hand = tuple(
        UpdateGroup(host, command, tuple(pills))
        for host, groups in sorted(hosts.items())
        # Within a host, the groups with a command first, by command; the one without last.
        for command, pills in sorted(groups.items(), key=lambda item: (item[0] is None, item[0] or ""))
    )
    note = None if updates["advisor_ok"] else _ADVISOR_UNREAD
    return UpdatesView(
        total=len(updates["updates"]),
        by_hand=by_hand,
        by_hand_count=by_hand_count,
        advisor=tuple(advisor),
        note=note,
    )


def spindown_colour(per_day: float) -> str:
    """Grafana's continuous-GrYlRd colour for spindowns a day, on 0-``SPINDOWN_SCALE_PER_DAY``."""
    share = min(max(per_day / SPINDOWN_SCALE_PER_DAY, 0.0), 1.0) * 2
    low, high = (_GR_YL_RD[0], _GR_YL_RD[1]) if share <= 1 else (_GR_YL_RD[1], _GR_YL_RD[2])
    mix = share if share <= 1 else share - 1
    return "#" + "".join(f"{round(a + (b - a) * mix):02x}" for a, b in zip(low, high, strict=True))


def power_colours(watts: float) -> tuple[str, str]:
    """(background, text colour) for an average power, by Grafana's thresholds; ("", "") from the top step."""
    background, ink = POWER_STEPS[0][1], POWER_STEPS[0][2]
    for floor, step_background, step_ink in POWER_STEPS:
        if watts >= floor:
            background, ink = step_background, step_ink
    return background, ink


def _spindown_view(spindowns: "SpindownData | None") -> SpindownView | None:
    if spindowns is None:
        return None
    rows = tuple(
        SpindownRow(name=d["name"], per_day=f"{d['per_day']:.1f}", colour=spindown_colour(d["per_day"]))
        for d in spindowns["disks"]
    )
    return SpindownView(rows=rows)


def _power_view(power: "PowerData | None") -> PowerView | None:
    if power is None:
        return None
    background, ink = power_colours(power["average_w"])
    source = power["entity"].removeprefix("sensor.").removesuffix("_power").replace("_", " ")
    return PowerView(
        source=source,
        average=f"{power['average_w']:.1f} W",
        background=background,
        ink=ink,
    )


def _cost_view(cost: "CostData | None") -> CostView | None:
    if cost is None:
        return None
    apps = sorted(
        ((app, usd) for app, usd in cost["by_app"].items() if (finite(usd) or 0.0) >= MIN_APP_COST_USD),
        key=lambda item: item[1],
        reverse=True,
    )
    largest = apps[0][1] if apps else 0.0
    rows = tuple(CostRow(app=app, usd=_usd(usd), bar=_bar(usd, largest)) for app, usd in apps)
    footnote = "API list prices."
    missing = cost.get("missing", [])
    if missing:
        footnote += f" Missing: {', '.join(missing)} (Prometheus did not answer)."
    return CostView(total=_usd(finite(cost["estimated_cost_usd"]) or 0.0), rows=rows, footnote=footnote)


def _about(text: str, estimated: bool) -> str:
    return f"about {text}" if estimated and text else text


def _traffic_view(traffic: TrafficData | None) -> TrafficView | None:
    if traffic is None:
        return None
    # The Traefik rows by visitors, then the Cloudflare rows in their configured order (a stable sort).
    sites = sorted(traffic.sites, key=lambda s: (s.source == "cloudflare", -s.visitors if s.source == "traefik" else 0))
    largest = max((s.visitors for s in sites), default=0)
    rows = tuple(
        TrafficRow(
            site=s.site,
            visitors=_about(f"{s.visitors:,}", s.estimated),
            page_loads=_about(f"{s.page_loads:,}", s.estimated),
            bar=_bar(s.visitors, largest),
            cloudflare=s.source == "cloudflare",
        )
        for s in sites
    )
    note = _TRAFFIC_NOTE if traffic.traefik_ok else _TRAFFIC_NOTE_NO_TRAEFIK
    if any(row.cloudflare for row in rows):
        note += f" {_TRAFFIC_NOTE_CLOUDFLARE}"
    heading_note = ""
    if traffic.traefik_ok:
        heading_note = _plural(traffic.total_visitors, "visitor", "visitors")
        if traffic.total_visitors_last_week is not None:
            heading_note += f", last week {traffic.total_visitors_last_week:,}"
    return TrafficView(
        heading_note=heading_note,
        rows=rows,
        note=note,
        cloudflare_line=_CLOUDFLARE_LINE.get(traffic.cloudflare),
    )


# ---------------------------------------------------------------------------
# Plain text
# ---------------------------------------------------------------------------

_TEXT_MARK: dict[Status, str] = {"act": "[!!]", "ok": "[ok]", "none": "[--]"}


def _updates_headline(updates: UpdatesView) -> str:
    """``16 containers have a newer image``, its own emphasised line (John, 2026-12-08)."""
    return f"{_plural(updates.total, 'container has', 'containers have')} a newer image"


def _text_line(parts: Line) -> str:
    return "".join(p.text for p in parts)


def render_text(view: ReportView) -> str:
    """Markdown-like plain text: the multipart fallback, the archived body and ``make report``'s output."""
    out = [f"# {view.title}", view.meta, ""]
    for board_row in view.board:
        detail = " · ".join(p.text for p in board_row.parts)
        out.append(f"{_TEXT_MARK[board_row.status]} {board_row.label}: {detail}")
    out += ["", "## Needs you", ""]
    if view.needs_you:
        for number, item in enumerate(view.needs_you, start=1):
            out.append(f"{number}. **{item.title}** {item.action}".rstrip())
    else:
        out.append("Nothing needs you this week.")
    if view.needs_you_note:
        out += ["", view.needs_you_note]

    updates = view.updates
    if updates is None:
        out += ["", "## Image updates", "", _NO_DATA["updates"]]
    else:
        out += ["", "## Image updates", ""]
        if not updates.total:
            out.append("Every image is up to date.")
        else:
            out += [f"**{_updates_headline(updates)}.**", ""]
        if updates.by_hand:
            out.append(f"To upgrade by hand ({updates.by_hand_count}):")
            for group in updates.by_hand:
                names = ", ".join(_pill_text(p) for p in group.pills)
                out.append(f"- {group.host} · {group.command or 'no make target'}: {names}")
        if updates.advisor:
            names = ", ".join(_pill_text(p) for p in updates.advisor)
            out.append(f"The Upgrade Advisor deploys these itself: {names}.")
        if updates.note:
            out.append(updates.note)

    errors = view.errors
    if errors is None:
        out += ["", "## Log errors", "", _NO_DATA["errors"]]
    else:
        heading = f"{errors.total:,}" + (
            f", last week {errors.previous_total:,}" if errors.previous_total is not None else ""
        )
        out += ["", f"## Log errors ({heading})", ""]
        if not errors.rows:
            out.append("No errors logged this week.")
        for row in errors.rows:
            status = f" ({row.status_text})" if row.status_text else ""
            out.append(f"- {row.service}{status}: {row.count}")

    out += ["", "## Data storage", ""]
    if view.storage is None:
        out.append(_NO_DATA["storage"])
    else:
        out += [f"- {_text_line(line)}" for line in view.storage.backups]
        out += [f"- {d.name} ({d.where}): {d.percent}% full, {d.size}" for d in view.storage.disks]
        if view.storage.note:
            out.append(view.storage.note)

    spindowns = view.spindowns
    if spindowns is None:
        out += ["", "## Disk spindowns", "", _NO_DATA["spindowns"]]
    else:
        out += ["", "## Disk spindowns (a day, on average)", ""]
        if not spindowns.rows:
            out.append("No spinning disks reported.")
        out += [f"- {r.name}: {r.per_day}" for r in spindowns.rows]

    out += ["", "## Power", ""]
    if view.power is None:
        out.append(_NO_DATA["power"])
    else:
        out.append(f"{view.power.source}: {view.power.average}")

    cost = view.cost
    if cost is None:
        out += ["", "## Claude cost", "", _NO_DATA["cost"]]
    else:
        out += ["", f"## Claude cost ({cost.total} this week)", ""]
        out += [f"- {row.app}: {row.usd}" for row in cost.rows]
        out.append(cost.footnote)

    traffic = view.traffic
    if traffic is None:
        out += ["", "## Site traffic", "", _NO_DATA["traffic"]]
    else:
        heading = f"## Site traffic ({traffic.heading_note})" if traffic.heading_note else "## Site traffic"
        out += ["", heading, ""]
        for t in traffic.rows:
            one = t.visitors.removeprefix("about ") == "1"
            visitors = ("visit" if one else "visits") if t.cloudflare else ("visitor" if one else "visitors")
            pages = "page" if t.page_loads.removeprefix("about ") == "1" else "pages"
            site = f"{t.site} ({CLOUDFLARE_MARK})" if t.cloudflare else t.site
            out.append(f"- {site}: {t.visitors} {visitors}, {t.page_loads} {pages}")
        out.append(traffic.note)
        if traffic.cloudflare_line:
            out.append(traffic.cloudflare_line)

    out += ["", "---", "", *view.footer]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# HTML (inline styles only: Gmail drops <style> and CSS variables)
# ---------------------------------------------------------------------------

_DOT: dict[Status, str] = {"act": "#d92d20", "ok": "#17b26a", "none": "#98a2b3"}
_TONE: dict[Tone, str] = {"plain": "", "bad": "color:#b42318;", "good": "color:#067647;", "muted": "color:#475467;"}
_FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
_WRAP = (
    f"max-width:640px;margin:0 auto;padding:24px 16px 16px;font-family:{_FONT};"
    "color:#101828;font-size:15px;line-height:1.5;"
)
_META = "font-size:13px;color:#475467;margin:0 0 2px;"
_TITLE = "font-size:22px;font-weight:700;margin:0 0 16px;"
_H2 = "font-size:17px;font-weight:700;margin:0 0 6px;"
_H2_NOTE = "font-size:14px;font-weight:400;color:#475467;"
_TABLE = "width:100%;border-collapse:collapse;font-size:14px;"
_BAR = "background:#98a2b3;height:10px;border-radius:2px;"
_SMALL = "font-size:13px;color:#475467;margin:0 0 20px;"
_LIST = "margin:0 0 20px;padding-left:20px;"
_CODE = "font-size:13px;background:#f2f4f7;padding:0 4px;border-radius:3px;"
_FOOTER = "border-top:1px solid #eaecf0;padding-top:10px;font-size:12px;color:#667085;"


def _esc(text: str) -> str:
    return html.escape(text, quote=True)


def _rich(text: str) -> str:
    """Escape *text*, then show `backticked` words as code."""
    return re.sub(r"`([^`]+)`", lambda m: f'<code style="{_CODE}">{m.group(1)}</code>', _esc(text))


def _part_html(part: Part) -> str:
    style = _TONE[part.tone] + ("font-weight:600;" if part.bold else "")
    return f'<span style="{style}">{_esc(part.text)}</span>' if style else _esc(part.text)


def _heading(text: str, note: str | None = None) -> str:
    extra = f' <span style="{_H2_NOTE}">{_esc(note)}</span>' if note else ""
    return f'<div style="{_H2}">{_esc(text)}{extra}</div>'


def _bar_cell(percent: int) -> str:
    return f'<td style="padding:3px 8px;"><div style="{_BAR}width:{percent}%;"></div></td>'


def _board_html(rows: tuple[BoardRow, ...]) -> str:
    out = [f'<table role="presentation" style="{_TABLE}margin:0 0 20px;">']
    for index, row in enumerate(rows):
        border = ' style="border-top:1px solid #eaecf0;"' if index else ""
        dot = (
            f'<span style="display:inline-block;width:10px;height:10px;border-radius:5px;'
            f'background:{_DOT[row.status]};margin-top:5px;"></span>'
        )
        detail = " · ".join(_part_html(p) for p in row.parts)
        out.append(
            f'<tr{border}><td style="width:14px;padding:6px 0;vertical-align:top;">{dot}</td>'
            f'<td style="padding:6px 8px;font-weight:600;width:110px;vertical-align:top;">{_esc(row.label)}</td>'
            f'<td style="padding:6px 0;">{detail}</td></tr>'
        )
    out.append("</table>")
    return "".join(out)


def _needs_you_html(view: ReportView) -> str:
    out = [_heading("Needs you")]
    if view.needs_you:
        list_margin = "margin:0 0 6px;padding-left:20px;" if view.needs_you_note else _LIST
        out.append(f'<ol style="{list_margin}">')
        last = len(view.needs_you) - 1
        for index, item in enumerate(view.needs_you):
            margin = "0" if index == last else "0 0 6px"
            action = f" {_rich(item.action)}" if item.action else ""
            out.append(f'<li style="margin:{margin};"><b>{_rich(item.title)}</b>{action}</li>')
        out.append("</ol>")
    else:
        out.append('<p style="margin:0 0 6px;color:#067647;">Nothing needs you this week.</p>')
        if not view.needs_you_note:
            out[-1] = out[-1].replace("margin:0 0 6px;", "margin:0 0 20px;")
    if view.needs_you_note:
        out.append(f'<p style="{_SMALL}">{_esc(view.needs_you_note)}</p>')
    return "".join(out)


def _errors_html(errors: ErrorsView | None) -> str:
    if errors is None:
        return _heading("Log errors") + f'<p style="{_SMALL}">{_esc(_NO_DATA["errors"])}</p>'
    note = f"{errors.total:,}" + (f", last week {errors.previous_total:,}" if errors.previous_total is not None else "")
    out = [_heading("Log errors", note)]
    if not errors.rows:
        out.append('<p style="margin:0 0 20px;">No errors logged this week.</p>')
        return "".join(out)
    out.append(f'<table role="presentation" style="{_TABLE}margin:0 0 4px;">')
    for index, row in enumerate(errors.rows):
        status = _part_html(row.status) if row.status else "—"
        muted = "" if row.status else "color:#475467;"
        if row.strip:
            # Two lines per service, so a phone (about 330 px of content) never scrolls sideways: the name with its
            # status beside it, then the strip with the count right after it (John, 2026-12-08).
            out.append(
                f'<tr><td style="padding:6px 0 2px;">{_esc(row.service)} '
                f'<span style="font-size:13px;{muted}">{status}</span></td></tr>'
                f'<tr><td style="padding:0 0 4px;">{_strip_html(row.strip, inline=True)}'
                f'<span style="white-space:nowrap;">{_esc(row.count)}</span></td></tr>'
            )
            continue
        widths = (" width:130px;", " width:52px;", " width:170px;") if index == 0 else ("", "", "")
        out.append(
            f'<tr><td style="padding:4px 0;{widths[0]}">{_esc(row.service)}</td>{_bar_cell(row.bar)}'
            f'<td style="padding:4px 0;text-align:right;{widths[1]}">{_esc(row.count)}</td>'
            f'<td style="padding:4px 0 4px 10px;font-size:13px;{muted}{widths[2]}">{status}</td></tr>'
        )
    out.append('</table><div style="margin:0 0 20px;"></div>')
    return "".join(out)


def _strip_html(levels: tuple[int, ...], inline: bool = False) -> str:
    """The week strip: one 7 x 14 px cell per block, a divider before the last 24 hours, a faint line between days."""
    divider = len(levels) - STRIP_RECENT_BLOCKS
    cells: list[str] = []
    for index, level in enumerate(levels):
        if index == divider:
            edge = "border-left:1px solid #98a2b3;"
        elif index and (len(levels) - index) % STRIP_RECENT_BLOCKS == 0:
            edge = "border-left:1px solid #f2f4f7;"
        else:
            edge = ""
        cells.append(f'<td style="width:7px;height:14px;padding:0;background:{STRIP_GREYS[level]};{edge}"></td>')
    place = "display:inline-table;vertical-align:middle;margin:2px 10px 2px 0;" if inline else ""
    return (
        f'<table role="presentation" style="border-collapse:collapse;border:1px solid #d0d5dd;{place}">'
        f"<tr>{''.join(cells)}</tr></table>"
    )


def _storage_html(storage: StorageView | None) -> str:
    if storage is None:
        return _heading("Data storage") + f'<p style="{_SMALL}">{_esc(_NO_DATA["storage"])}</p>'
    out = [_heading("Data storage")]
    if storage.backups:
        items = "".join(f"<li>{''.join(_part_html(p) for p in line)}</li>" for line in storage.backups)
        out.append(f'<ul style="margin:0 0 8px;padding-left:20px;">{items}</ul>')
    if storage.disks:
        size_cell = "padding:3px 0 3px 10px;text-align:right;white-space:nowrap;font-size:13px;color:#475467;"
        out.append(f'<table role="presentation" style="{_TABLE}margin:0 0 4px;">')
        for index, disk in enumerate(storage.disks):
            widths = (" width:130px;", " width:44px;", " width:110px;") if index == 0 else ("", "", "")
            tone = _TONE["bad"] + "font-weight:600;" if disk.full else ""
            fill = "#d92d20" if disk.full else "#98a2b3"
            # The bar is the disk itself: a light track, filled to the share used.
            bar = (
                f'<td style="padding:3px 8px;"><div style="background:#eaecf0;height:10px;border-radius:2px;">'
                f'<div style="background:{fill};height:10px;border-radius:2px;width:{disk.percent}%;"></div></div></td>'
            )
            out.append(
                f'<tr><td style="padding:3px 0;{widths[0]}">{_esc(disk.name)} '
                f'<span style="font-size:11px;color:#475467;">{_esc(disk.where)}</span></td>{bar}'
                f'<td style="padding:3px 0;text-align:right;{widths[1]}{tone}">{disk.percent}%</td>'
                f'<td style="{size_cell}{widths[2]}">{_esc(disk.size)}</td></tr>'
            )
        out.append("</table>")
    if storage.note:
        out.append(f'<div style="{_SMALL}">{_esc(storage.note)}</div>')
    else:
        out.append('<div style="margin:0 0 20px;"></div>')
    return "".join(out)


_PILL = "display:inline-block;padding:1px 8px;border-radius:3px;font-weight:600;"


def _spindowns_html(spindowns: SpindownView | None) -> str:
    if spindowns is None:
        return _heading("Disk spindowns") + f'<p style="{_SMALL}">{_esc(_NO_DATA["spindowns"])}</p>'
    out = [_heading("Disk spindowns", "a day, on average")]
    if not spindowns.rows:
        out.append(f'<p style="{_SMALL}">No spinning disks reported.</p>')
        return "".join(out)
    out.append(f'<table role="presentation" style="{_TABLE}margin:0 0 20px;width:auto;">')
    for row in spindowns.rows:
        out.append(
            f'<tr><td style="padding:3px 16px 3px 0;">{_esc(row.name)}</td>'
            f'<td style="padding:3px 0;"><span style="{_PILL}background:{row.colour};color:#101828;">'
            f"{_esc(row.per_day)}</span></td></tr>"
        )
    out.append("</table>")
    return "".join(out)


def _power_html(power: PowerView | None) -> str:
    if power is None:
        return _heading("Power") + f'<p style="{_SMALL}">{_esc(_NO_DATA["power"])}</p>'
    pill = f"{_PILL}background:{power.background};color:{power.ink};" if power.background else "font-weight:600;"
    return (
        _heading("Power", power.source)
        + f'<p style="margin:0 0 20px;"><span style="{pill}">{_esc(power.average)}</span></p>'
    )


def _updates_html(updates: UpdatesView | None) -> str:
    if updates is None:
        return _heading("Image updates") + f'<p style="{_SMALL}">{_esc(_NO_DATA["updates"])}</p>'
    out = [_heading("Image updates")]
    if not updates.total:
        out.append('<p style="margin:0 0 20px;color:#067647;">Every image is up to date.</p>')
        return "".join(out)
    out.append(f'<p style="{_HEADLINE}">{_esc(_updates_headline(updates))}</p>')
    if updates.by_hand:
        out.append(f'<div style="{_SUBHEAD}">To upgrade by hand ({updates.by_hand_count})</div>')
        for group in updates.by_hand:
            # The host is the group's subheading, its command on the same line (John, 2026-12-08).
            command = (
                f'<code style="{_CODE}">{_esc(group.command)}</code>'
                if group.command
                else '<span style="font-weight:400;color:#475467;">no make target</span>'
            )
            pills = "".join(_update_pill_html(p) for p in group.pills)
            out.append(f'<div style="{_HOST}">{_esc(group.host)} &nbsp;{command}</div><div>{pills}</div>')
    if updates.advisor:
        out.append(f'<div style="{_SUBHEAD}margin-top:12px;">The Upgrade Advisor deploys these itself</div>')
        out.append(f'<div style="margin:0 0 4px;">{"".join(_update_pill_html(p) for p in updates.advisor)}</div>')
    out.append(f'<div style="{_SMALL}margin-top:4px;">{_KEY_HTML}</div>')
    if updates.note:
        out.append(f'<div style="{_SMALL}">{_esc(updates.note)}</div>')
    return "".join(out)


_HEADLINE = "font-size:16px;font-weight:600;margin:0 0 12px;"
_SUBHEAD = "font-weight:600;margin:0 0 6px;"
_HOST = "font-size:14px;font-weight:600;color:#101828;margin:10px 0 4px;"
_UPDATE_PILL = (
    "display:inline-block;padding:1px 8px;margin:0 4px 4px 0;border:1px solid;border-radius:10px;"
    "font-size:13px;line-height:20px;white-space:nowrap;"
)
# (border, background, text): green a minor update, orange a major version, white a version unknown, red waiting.
_PILL_COLOURS: dict[str, tuple[str, str, str]] = {
    "minor": ("#75e0a7", "#ecfdf3", "#085d3a"),
    "major": ("#f7b27a", "#fef6ee", "#93370d"),
    "unknown": ("#98a2b3", "#ffffff", "#101828"),
    "waiting": ("#fda29b", "#fef3f2", "#b42318"),
}


def _pill_swatch(kind: str, text: str) -> str:
    border, background, ink = _PILL_COLOURS[kind]
    return f'<span style="{_UPDATE_PILL}border-color:{border};background:{background};color:{ink};">{text}</span>'


_KEY_HTML = "".join(
    _pill_swatch(kind, label)
    for kind, label in (("minor", "minor"), ("major", "major version"), ("unknown", "version unknown"))
)


def _update_pill_html(pill: UpdatePill) -> str:
    """One container as a pill coloured by its update: the name, then its versions and the advisor's verdict."""
    extra = " · ".join(part for part in (pill.versions, pill.note) if part)
    text = f"{_esc(pill.name)} · {_esc(extra)}" if extra else _esc(pill.name)
    return _pill_swatch("waiting" if pill.waiting else pill.kind, text)


def _cost_html(cost: CostView | None) -> str:
    if cost is None:
        return _heading("Claude cost") + f'<p style="{_SMALL}">{_esc(_NO_DATA["cost"])}</p>'
    out = [_heading("Claude cost", f"{cost.total} this week")]
    out.append(f'<table role="presentation" style="{_TABLE}margin:0 0 4px;">')
    for index, row in enumerate(cost.rows):
        widths = (" width:150px;", " width:70px;") if index == 0 else ("", "")
        out.append(
            f'<tr><td style="padding:3px 0;{widths[0]}">{_esc(row.app)}</td>{_bar_cell(row.bar)}'
            f'<td style="padding:3px 0;text-align:right;{widths[1]}">{_esc(row.usd)}</td></tr>'
        )
    out.append("</table>")
    out.append(f'<div style="{_SMALL}">{_esc(cost.footnote)}</div>')
    return "".join(out)


def _traffic_html(traffic: TrafficView | None) -> str:
    if traffic is None:
        return _heading("Site traffic") + f'<p style="{_SMALL}">{_esc(_NO_DATA["traffic"])}</p>'
    head = "text-align:right;padding:2px 0 2px 10px;"
    nowrap = "text-align:right;white-space:nowrap;"  # "about −57%" on one line at phone width
    out = [_heading("Site traffic", traffic.heading_note or None)]
    out.append(f'<table role="presentation" style="{_TABLE}margin:0 0 6px;">')
    out.append(
        '<tr style="color:#475467;font-size:12px;"><td style="padding:2px 0;">Site</td><td></td>'
        f'<td style="text-align:right;padding:2px 0;">Visitors</td><td style="{head}">Pages</td></tr>'
    )
    for index, row in enumerate(traffic.rows):
        widths = (" width:110px;", " width:56px;", " width:46px;") if index == 0 else ("",) * 3
        mark = f' <span style="font-size:11px;color:#475467;">{CLOUDFLARE_MARK}</span>' if row.cloudflare else ""
        out.append(
            f'<tr><td style="padding:3px 0;{widths[0]}">{_esc(row.site)}{mark}</td>{_bar_cell(row.bar)}'
            f'<td style="{nowrap}{widths[1]}">{_esc(row.visitors)}</td>'
            f'<td style="{nowrap}padding-left:10px;{widths[2]}">{_esc(row.page_loads)}</td></tr>'
        )
    out.append("</table>")
    note = "font-size:12px;color:#475467;line-height:1.45;"
    if traffic.cloudflare_line:
        out.append(f'<div style="{note}margin:0 0 4px;">{_esc(traffic.note)}</div>')
        out.append(f'<div style="{note}margin:0 0 20px;color:#667085;">{_esc(traffic.cloudflare_line)}</div>')
    else:
        out.append(f'<div style="{note}margin:0 0 20px;">{_esc(traffic.note)}</div>')
    return "".join(out)


def render_html(view: ReportView) -> str:
    """The email's HTML body: layout A, inline styles only, every value escaped."""
    footer = "<br>".join(_esc(line) for line in view.footer)
    return (
        "<!DOCTYPE html>"
        '<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{_esc(view.subject)}</title></head>"
        '<body style="margin:0;padding:0;background:#ffffff;">'
        f'<div style="{_WRAP}">'
        f'<div style="{_META}">{_esc(view.meta)}</div>'
        f'<div style="{_TITLE}">{_esc(view.title)}</div>'
        f"{_board_html(view.board)}"
        f"{_needs_you_html(view)}"
        f"{_updates_html(view.updates)}"
        f"{_errors_html(view.errors)}"
        f"{_storage_html(view.storage)}"
        f"{_spindowns_html(view.spindowns)}"
        f"{_power_html(view.power)}"
        f"{_cost_html(view.cost)}"
        f"{_traffic_html(view.traffic)}"
        f'<div style="{_FOOTER}">{footer}</div>'
        "</div></body></html>"
    )
