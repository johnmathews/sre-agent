"""LangChain tool that answers "what changed?" by merging three change sources into one timeline.

Three read-only sources, fetched concurrently:

- Upgrade deploys: the Upgrade Advisor's SQLite store, opened read-only (``store.connect_readonly``).
- Proxmox tasks: ``GET /nodes/{node}/tasks`` with ``since``, plus the guest lists to name each task's guest.
- Container lifecycle events: the ``docker-events`` stream in Loki, parsed as ``loki_correlate_changes`` parses it.

A source that is not configured or fails prints one line saying so, and the rest still shows. Deploy safety: like
``upgrade_status``, this module imports only ``store`` from the advisor package, never the code that deploys.
"""

import asyncio
import logging
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from langchain_core.tools import ToolException, tool  # pyright: ignore[reportUnknownVariableType]
from pydantic import BaseModel, Field

from src.agent.tools._common import format_utc, host_key, parse_time
from src.agent.tools.loki import (
    _EXPECTED_QUERY_ERRORS,  # pyright: ignore[reportPrivateUsage]
    _datetime_to_nanoseconds,  # pyright: ignore[reportPrivateUsage]
    _docker_events_query,  # pyright: ignore[reportPrivateUsage]
    _ensure_success,  # pyright: ignore[reportPrivateUsage]
    _failure_reason,  # pyright: ignore[reportPrivateUsage]
    _lifecycle_events_from_response,  # pyright: ignore[reportPrivateUsage]
    _query_loki,  # pyright: ignore[reportPrivateUsage]
)
from src.agent.tools.proxmox import _pve_get  # pyright: ignore[reportPrivateUsage]
from src.config import get_settings
from src.upgrades import store

logger = logging.getLogger(__name__)

HOST_PATTERN = r"^[A-Za-z0-9_. -]+$"
MAX_WINDOW = timedelta(days=7)
MAX_EVENTS_SHOWN = 150
PROXMOX_TASK_LIMIT = 500
LOKI_LINE_LIMIT = 500
MAX_DETAIL_CHARS = 160


class WhatChangedInput(BaseModel):
    """Input for the what_changed tool."""

    since: str = Field(
        default="24h",
        description=(
            "Start of the window, at most 7 days back; the window ends now. Accepted forms: a duration before now "
            "('24h', '-24h', 'now-24h'; units ms, s, m, h, d, w; compound like '1h30m'), RFC3339 like "
            "'2026-11-11T13:00:00Z' (no zone means UTC), or Unix epoch seconds."
        ),
        max_length=64,
    )
    host: str | None = Field(
        default=None,
        description=(
            "Optional host, e.g. 'infra' or 'media': keeps container events with this Loki hostname and Proxmox "
            "tasks of the guest with this name (the node's own tasks when it names the node). Upgrade deploys "
            "record no host and are never filtered."
        ),
        max_length=64,
        pattern=HOST_PATTERN,
    )


@dataclass(frozen=True)
class Change:
    """One change on the timeline."""

    at: datetime
    source: str  # "deploy" | "proxmox" | "container"
    text: str


@dataclass
class SourceResult:
    """What one source found: its changes and its header line. ``ok`` is False when it was configured but failed."""

    changes: list[Change]
    status: str
    ok: bool
    configured: bool = True


def _cut(text: str, limit: int = MAX_DETAIL_CHARS) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


# --- Upgrade deploys ---


def read_deploys(path: str, since: datetime) -> list[Change]:
    """Deploys started at or after ``since``, with their container and versions. Runs in a worker thread.

    Raises ``FileNotFoundError`` or ``sqlite3.Error``.
    """
    if not Path(path).is_file():
        raise FileNotFoundError(f"file not found: {path}")
    conn = store.connect_readonly(path)
    try:
        changes: list[Change] = []
        verdicts: dict[int, str] = {}
        for deploy in store.deploys_since(conn, since):
            if deploy.verdict_id not in verdicts:
                verdict = store.get_verdict(conn, deploy.verdict_id)
                verdicts[deploy.verdict_id] = (
                    f"verdict {deploy.verdict_id} (unreadable)"
                    if verdict is None
                    else f"{verdict.container} {verdict.running_version or '?'} -> {verdict.candidate_version or '?'}"
                )
            detail = f": {_cut(deploy.detail)}" if deploy.detail.strip() else ""
            changes.append(
                Change(deploy.started_at, "deploy", f"{verdicts[deploy.verdict_id]}: {deploy.outcome}{detail}")
            )
        return changes
    finally:
        conn.close()


async def _deploys(since: datetime) -> SourceResult:
    path = get_settings().upgrade_advisor_db_path
    if not path:
        return SourceResult([], "Upgrade deploys: not configured (UPGRADE_ADVISOR_DB_PATH is empty)", True, False)
    try:
        changes = await asyncio.to_thread(read_deploys, path, since)
    except (OSError, sqlite3.Error) as e:
        reason = str(e) if isinstance(e, FileNotFoundError) else f"{type(e).__name__}: {e}"
        logger.warning("what_changed: advisor DB unavailable: %s", reason)
        return SourceResult([], f"Upgrade deploys: unavailable: {reason}", False)
    return SourceResult(changes, f"Upgrade deploys: {len(changes)} (not filtered by host)", True)


# --- Proxmox tasks ---


def _pve_reason(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.TimeoutException):
        return f"timed out ({type(exc).__name__})"
    return f"{type(exc).__name__}: {exc}"


async def _guest_names(node: str) -> dict[str, str]:
    """VMID (as text) -> guest name, from the node's qemu and lxc lists."""
    names: dict[str, str] = {}
    for kind in ("qemu", "lxc"):
        data = await _pve_get(f"/nodes/{node}/{kind}")
        entries = data.get("data", [])
        if isinstance(entries, list):
            for entry in entries:  # pyright: ignore[reportUnknownVariableType]
                if isinstance(entry, dict) and "vmid" in entry:
                    names[str(entry["vmid"])] = str(entry.get("name", ""))  # pyright: ignore[reportUnknownArgumentType]
    return names


def proxmox_changes(
    tasks: list[dict[str, object]], names: dict[str, str] | None, node: str, host: str | None
) -> list[Change]:
    """One change per task; with ``host``, only that guest's tasks (or the node's own when ``host`` is the node)."""
    changes: list[Change] = []
    wanted = host_key(host) if host else None
    for task in tasks:
        start = task.get("starttime")
        if not isinstance(start, int | float) or isinstance(start, bool):
            continue
        guest_id = str(task.get("id") or "")
        guest_name = (names or {}).get(guest_id, "") if guest_id else ""
        if wanted is not None:
            target = guest_name if guest_id else node
            if host_key(target) != wanted:
                continue
        guest = f" {guest_id}" + (f" ({guest_name})" if guest_name else "") if guest_id else ""
        status = str(task.get("status") or "running")
        changes.append(
            Change(
                datetime.fromtimestamp(start, tz=UTC),
                "proxmox",
                f"{task.get('type', 'task')}{guest} by {task.get('user', '?')}: {_cut(status)}",
            )
        )
    return changes


async def _proxmox(since: datetime, host: str | None) -> SourceResult:
    settings = get_settings()
    if not settings.proxmox_url:
        return SourceResult([], "Proxmox tasks: not configured (PROXMOX_URL is empty)", True, False)
    node = settings.proxmox_node
    params = {"since": str(int(since.timestamp())), "limit": str(PROXMOX_TASK_LIMIT), "source": "all"}
    tasks_result, names_result = await asyncio.gather(
        _pve_get(f"/nodes/{node}/tasks", params=params), _guest_names(node), return_exceptions=True
    )
    if isinstance(tasks_result, BaseException):
        if not isinstance(tasks_result, httpx.HTTPError):
            raise tasks_result
        reason = _pve_reason(tasks_result)
        logger.warning("what_changed: Proxmox tasks unavailable: %s", reason)
        return SourceResult([], f"Proxmox tasks: unavailable: {reason}", False)
    names: dict[str, str] | None = None
    note = ""
    if isinstance(names_result, BaseException):
        if not isinstance(names_result, httpx.HTTPError):
            raise names_result
        reason = _pve_reason(names_result)
        if host:
            # Without names, a guest's tasks cannot be matched to the host: say so rather than show none.
            return SourceResult(
                [], f"Proxmox tasks: unavailable: guest names failed ({reason}), needed for host", False
            )
        note = f"; guest names unavailable ({reason})"
    else:
        names = names_result
    raw = tasks_result.get("data", [])
    tasks: list[dict[str, object]] = (
        [t for t in raw if isinstance(t, dict)] if isinstance(raw, list) else []  # pyright: ignore[reportUnknownVariableType]
    )
    changes = proxmox_changes(tasks, names, node, host)
    capped = (
        f" (the newest {PROXMOX_TASK_LIMIT} read; older ones not shown)" if len(tasks) >= PROXMOX_TASK_LIMIT else ""
    )
    return SourceResult(changes, f"Proxmox tasks: {len(changes)}{capped}{note}", True)


# --- Container lifecycle (Loki docker-events) ---


async def _containers(since: datetime, now: datetime, host: str | None) -> SourceResult:
    if not get_settings().loki_url:
        return SourceResult([], "Container events: not configured (LOKI_URL is empty)", True, False)
    params = {
        "query": _docker_events_query(host, None),
        "start": _datetime_to_nanoseconds(since),
        "end": _datetime_to_nanoseconds(now),
        "limit": str(LOKI_LINE_LIMIT),
        "direction": "backward",
    }
    try:
        response = _ensure_success(await _query_loki("/loki/api/v1/query_range", params))  # type: ignore[arg-type]
    except _EXPECTED_QUERY_ERRORS as e:
        reason = _failure_reason(e)
        logger.warning("what_changed: container events unavailable: %s", reason)
        return SourceResult([], f"Container events: unavailable: {reason}", False)
    lines = sum(len(s.get("values", [])) for s in response.get("data", {}).get("result", []))
    events, unparseable = _lifecycle_events_from_response(response, None)
    changes = [Change(e.timestamp, "container", f"{e.hostname}/{e.service}: {e.message}") for e in events]
    status = f"Container events: {len(changes)} from docker-events"
    if lines >= LOKI_LINE_LIMIT:
        status += f" (the newest {LOKI_LINE_LIMIT} lines read; older ones not shown)"
    if unparseable:
        status += f"; {unparseable} line(s) were not docker events JSON and were skipped"
    return SourceResult(changes, status, True)


# --- The tool ---


def parse_window(since: str, now: datetime) -> datetime:
    """The window's start; raises ``ToolException`` for a bad form, a future time or more than ``MAX_WINDOW``."""
    try:
        start = parse_time(since, now)
    except ValueError as e:
        raise ToolException(str(e)) from e
    if start >= now:
        raise ToolException(f"since {since!r} is not in the past; use a duration like '24h' or an earlier time")
    if now - start > MAX_WINDOW:
        raise ToolException(f"since {since!r} is more than 7 days back; the window is at most 7 days")
    return start


def format_changes(results: list[SourceResult], start: datetime, now: datetime, host: str | None) -> str:
    """Header (window, host, one line per source), then the merged timeline, oldest first."""
    changes = sorted((c for r in results for c in r.changes), key=lambda c: c.at)
    lines = [
        f"What changed from {format_utc(start)} to {format_utc(now)} (UTC), host: {host or 'all'}",
        *[r.status for r in results],
        "",
    ]
    if not changes:
        lines.append("No changes found in the window.")
        return "\n".join(lines)
    shown = changes[-MAX_EVENTS_SHOWN:]
    heading = f"Timeline, oldest first ({len(changes)} changes"
    heading += f"; showing the newest {MAX_EVENTS_SHOWN})" if len(changes) > len(shown) else ")"
    lines.append(heading)
    lines.extend(f"  [{format_utc(c.at)}] [{c.source}] {c.text}" for c in shown)
    return "\n".join(lines)


TOOL_DESCRIPTION = (
    "List what changed in the homelab over a window ending now, as one timeline: Upgrade Advisor deploys, Proxmox "
    "tasks (backups, migrations, snapshots, guest starts and stops) and container lifecycle events from Loki "
    "(start, stop, restart, die, kill, oom, unhealthy). Use this for questions like 'what changed since yesterday?', "
    "'did anything change on media this week?' or 'what happened before this alert?'.\n\n"
    "`since` is at most 7 days back (default 24h). `host` keeps one host's container events and Proxmox tasks; "
    "deploys are never filtered by host. For error and warning log lines around a moment, use "
    "loki_correlate_changes.\n\n"
    "Read-only. A source that is not configured or fails prints one line saying so, and the rest still shows."
)


@tool("what_changed", args_schema=WhatChangedInput)  # pyright: ignore[reportUnknownParameterType]
async def what_changed(since: str = "24h", host: str | None = None) -> str:
    """Upgrade deploys, Proxmox tasks and container lifecycle events in one timeline. See TOOL_DESCRIPTION."""
    now = datetime.now(UTC)
    start = parse_window(since, now)
    logger.info("What changed: since=%s host=%s", format_utc(start), host or "*")
    results = list(await asyncio.gather(_deploys(start), _proxmox(start, host), _containers(start, now, host)))
    configured = [r for r in results if r.configured]
    if not configured:
        raise ToolException("No change source configured: " + "; ".join(r.status for r in results))
    if not any(r.ok for r in configured):
        raise ToolException("No change data: " + "; ".join(r.status for r in configured))
    return format_changes(results, start, now, host)


what_changed.description = TOOL_DESCRIPTION
what_changed.handle_tool_error = True
