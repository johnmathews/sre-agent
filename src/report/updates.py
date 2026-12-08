"""Image updates for the weekly report: which containers have a newer image, and who upgrades each.

Two read-only sources, the same the ``upgrade_status`` tool reads:

- The container-status exporter in Prometheus (``container_image_outdated``, ``container_image_info``): every
  container with a newer image, its host and its versions.
- The Upgrade Advisor's store: the containers it reviews and its latest verdict on each. A container it reviews is
  upgraded by the advisor (``upgrade`` deploys, ``hold`` waits, ``needs_you`` waits for John); every other outdated
  container is upgraded by hand.

The Grafana image alerts the report used to count are not used: they cover a different, smaller set.
``collect_image_updates`` never raises; a failed exporter query gives None, a failed advisor store leaves every
container "by hand" and sets ``advisor_ok`` False.
"""

import asyncio
import logging
import sqlite3
from pathlib import Path
from typing import Literal, NotRequired, TypedDict

import httpx

from src.agent.tools.upgrade_status import _vector, exporter_images  # pyright: ignore[reportPrivateUsage]
from src.config import get_settings, parse_upgrade_commands
from src.upgrades import store

logger = logging.getLogger(__name__)

AdvisorState = Literal["upgrade", "hold", "needs_you"]
# The hold reason is the advisor summary's text before its first colon ("too new: first seen ..."), cut to this.
HOLD_REASON_CHARS = 40


class ImageUpdate(TypedDict):
    container: str
    host: str  # the exporter's host name: "media vm", "agent lxc"
    current: str
    available: str
    advisor: AdvisorState | None  # the advisor's latest verdict; None = not reviewed, upgraded by hand
    reason: str  # a hold's reason, "" otherwise
    command: NotRequired[str | None]  # REPORT_UPGRADE_COMMANDS' command for it; absent in reports before 2026-12-08


class ImageUpdatesData(TypedDict):
    updates: list[ImageUpdate]
    advisor_ok: bool


def _reason(verdict: str, summary: str) -> str:
    if verdict != "hold":
        return ""
    reason = summary.split(":", 1)[0].strip()
    return reason if len(reason) <= HOLD_REASON_CHARS else reason[: HOLD_REASON_CHARS - 1].rstrip() + "…"


def _advisor_verdicts() -> dict[str, tuple[AdvisorState, str]]:
    """Container -> (latest verdict, hold reason), every container. Raises OSError or sqlite3.Error; runs in a thread.

    Reads the store itself, not through the ``upgrade_status`` tool's ``read_advisor``, which keeps only the first 50
    verdicts for display: a container cut off there would be listed as "by hand".
    """
    path = get_settings().upgrade_advisor_db_path
    if not path:
        return {}
    if not Path(path).is_file():
        raise FileNotFoundError(f"file not found: {path}")
    conn = store.connect_readonly(path)
    try:
        verdicts = store.latest_verdicts(conn)
    finally:
        conn.close()
    return {v.container: (v.verdict, _reason(v.verdict, v.summary)) for v in verdicts}


async def collect_image_updates() -> ImageUpdatesData | None:
    """Every outdated container, by host then name, with the advisor's verdict where it reviews it."""
    try:
        outdated, info = await asyncio.gather(_vector("container_image_outdated"), _vector("container_image_info"))
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Image updates: the exporter could not be read: %s", type(exc).__name__)
        return None
    advisor_ok = True
    try:
        verdicts = await asyncio.to_thread(_advisor_verdicts)
    except (OSError, sqlite3.Error) as exc:
        logger.warning("Image updates: the advisor store could not be read: %s", type(exc).__name__)
        verdicts, advisor_ok = {}, False
    commands = parse_upgrade_commands(get_settings().report_upgrade_commands)
    updates: list[ImageUpdate] = []
    for image in exporter_images(outdated, info):
        if image.outdated is not True:
            continue
        verdict, reason = verdicts.get(image.container, (None, ""))
        updates.append(
            ImageUpdate(
                container=image.container,
                host=image.host,
                current=image.current_version,
                available=image.available_version,
                advisor=verdict,
                reason=reason,
                command=commands.get(image.container),
            )
        )
    updates.sort(key=lambda u: (u["host"], u["container"]))
    return ImageUpdatesData(updates=updates, advisor_ok=advisor_ok)
