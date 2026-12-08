"""Disk spindowns and power for the weekly report: the same numbers as two panels of Grafana's Home Server dashboard.

- **Spindowns** (panel "Total Spindowns"): ``SPINDOWN_QUERY`` counts, per HDD, the minutes in which the disk went
  from spinning to standby (``disk_power_state`` 0 now and not 0 a minute before), over the report's period; the
  email shows it per day. The exporter labels every disk ``pool="none"``, so TrueNAS ``disk.query`` names it: its
  ``lunid`` is the WWN at the end of ``device_id``, and it carries the pool and serial (``sdX`` names move at boot).
  Without TrueNAS a disk is named by its WWN.
- **Power** (panel "Tech Shelf Power"): ``avg_over_time`` of Home Assistant's power sensor
  ``REPORT_POWER_ENTITY`` (default ``sensor.tech_shelf_power``) over the period, and the energy that average means.

Both read Prometheus. ``collect_spindowns`` and ``collect_power`` never raise: a failure is None ("no data").
"""

import logging
import re
from typing import TypedDict

import httpx

from src.agent.tools._common import promql_string
from src.agent.tools.truenas_rpc import TruenasError, truenas_session
from src.agent.tools.upgrade_status import _vector  # pyright: ignore[reportPrivateUsage]
from src.config import get_settings

logger = logging.getLogger(__name__)

# Grafana's query, with the period as a parameter.
SPINDOWN_QUERY = (
    "sum by (hostname, device_id) (sum_over_time(clamp_min("
    '(disk_power_state{{type="hdd"}} == bool 0) - (disk_power_state{{type="hdd"}} offset 1m == bool 0), 0)'
    "[{days}d:1m]))"
)
POWER_QUERY = "avg_over_time(homeassistant_sensor_power_w{{entity={entity}}}[{days}d])"
_WWN = re.compile(r"wwn-0x([0-9a-fA-F]+)$")


class DiskSpindowns(TypedDict):
    name: str  # "tank · K3S04BKQ", or the WWN without TrueNAS
    spindowns: int  # over the period
    per_day: float


class SpindownData(TypedDict):
    disks: list[DiskSpindowns]
    days: int


class PowerData(TypedDict):
    entity: str
    average_w: float
    kwh: float  # the average over the period, as energy
    days: int


def _number(series: dict[str, object]) -> float | None:
    value = series.get("value")
    if not isinstance(value, list) or len(value) < 2:
        return None
    try:
        number = float(value[1])
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


async def _disk_names() -> dict[str, str]:
    """WWN (lower case, no ``0x``) -> "pool · serial" from TrueNAS; empty when TrueNAS is not configured."""
    if not get_settings().truenas_url:
        return {}
    async with truenas_session() as client:
        disks = await client.call("disk.query", [], {"extra": {"pools": True}})
    names: dict[str, str] = {}
    for disk in disks if isinstance(disks, list) else []:
        if isinstance(disk, dict) and disk.get("lunid"):
            label = " · ".join(str(part) for part in (disk.get("pool"), disk.get("serial")) if part)
            names[str(disk["lunid"]).lower()] = label or str(disk.get("name", "?"))
    return names


async def collect_spindowns(lookback_days: int) -> SpindownData | None:
    """Spindowns per HDD over the period, by name. None when Prometheus did not answer."""
    try:
        series = await _vector(SPINDOWN_QUERY.format(days=lookback_days))
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Disk spindowns: Prometheus could not be read: %s", type(exc).__name__)
        return None
    try:
        names = await _disk_names()
    except (TruenasError, OSError, ValueError) as exc:
        logger.warning("Disk spindowns: TrueNAS names could not be read: %s", type(exc).__name__)
        names = {}
    disks: list[DiskSpindowns] = []
    for item in series:
        count = _number(item)
        if count is None:
            continue
        metric = item.get("metric", {})
        device = str(metric.get("device_id", "?")) if isinstance(metric, dict) else "?"
        found = _WWN.search(device)
        wwn = found.group(1).lower() if found else device.rsplit("/", 1)[-1]
        disks.append(
            DiskSpindowns(
                name=names.get(wwn, wwn), spindowns=round(count), per_day=round(count / max(lookback_days, 1), 1)
            )
        )
    disks.sort(key=lambda d: d["name"])
    return SpindownData(disks=disks, days=lookback_days)


async def collect_power(lookback_days: int) -> PowerData | None:
    """The power sensor's average over the period. None when it is not set, has no data or Prometheus failed."""
    entity = get_settings().report_power_entity
    if not entity:
        return None
    try:
        series = await _vector(POWER_QUERY.format(entity=promql_string(entity), days=lookback_days))
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Power: Prometheus could not be read: %s", type(exc).__name__)
        return None
    average = _number(series[0]) if series else None
    if average is None:
        return None
    return PowerData(
        entity=entity,
        average_w=round(average, 1),
        kwh=round(average * 24 * lookback_days / 1000, 1),
        days=lookback_days,
    )
