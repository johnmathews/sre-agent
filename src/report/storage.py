"""Disk use for the weekly report's Data storage section: the NAS pools and the Proxmox host's guest storage.

Two read-only sources, asked at the same time:

- TrueNAS ``pool.query``: each pool's ``size`` and ``allocated``, the numbers the TrueNAS UI shows (and
  ``truenas_pool_status`` reports).
- Proxmox ``/nodes/{node}/storage``: each local block storage the guests' disks live on (types ``zfspool``,
  ``lvmthin``, ``lvm``) with its ``total`` and ``used``, the numbers the Proxmox UI shows. Directory, network and
  PBS storages are left out: a ``dir`` storage on the root pool repeats its free space, and PBS has its own line
  from the PBS collector.

One source failing costs only its own rows: its name goes in ``missing``. With no source configured, or none that
answered, ``collect_storage`` returns None ("no data"). It never raises.
"""

import asyncio
import logging
from typing import NotRequired, TypedDict

import httpx

from src.agent.tools.proxmox import _pve_get  # pyright: ignore[reportPrivateUsage]
from src.agent.tools.truenas_rpc import TruenasError, truenas_session
from src.config import get_settings

logger = logging.getLogger(__name__)

# Proxmox storage types that hold guest disks on the host itself.
GUEST_STORAGE_TYPES = frozenset({"zfspool", "lvmthin", "lvm"})


class DiskUsage(TypedDict):
    name: str  # the pool or storage name: "tank", "local-zfs"
    where: str  # "NAS" or "Proxmox"
    used_bytes: int
    total_bytes: int
    usage_percent: float


class StorageData(TypedDict):
    disks: list[DiskUsage]
    missing: NotRequired[list[str]]  # sources that did not answer: "NAS", "Proxmox"


def _int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int | float):
        return int(value)
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return 0


def _flag(value: object) -> bool:
    """A Proxmox 0/1 flag, also read right when it comes as a JSON boolean."""
    return value if isinstance(value, bool) else _int(value) != 0


def _disk(name: str, where: str, used: int, total: int) -> DiskUsage:
    percent = round(used / total * 100, 1) if total > 0 else 0.0
    return DiskUsage(name=name, where=where, used_bytes=used, total_bytes=total, usage_percent=percent)


def nas_disks(pools: object) -> list[DiskUsage]:
    """TrueNAS ``pool.query`` rows as disks, largest first."""
    disks: list[DiskUsage] = []
    for pool in pools if isinstance(pools, list) else []:
        if not isinstance(pool, dict):
            continue
        total = _int(pool.get("size"))
        if total <= 0:
            continue
        disks.append(_disk(str(pool.get("name", "?")), "NAS", _int(pool.get("allocated")), total))
    return sorted(disks, key=lambda d: -d["total_bytes"])


def proxmox_disks(storages: object) -> list[DiskUsage]:
    """Proxmox ``/nodes/{node}/storage`` rows as disks: active, local, guest-disk storages only."""
    disks: list[DiskUsage] = []
    for storage in storages if isinstance(storages, list) else []:
        if not isinstance(storage, dict) or storage.get("type") not in GUEST_STORAGE_TYPES:
            continue
        if _flag(storage.get("shared")) or not _flag(storage.get("active", 1)):
            continue
        total = _int(storage.get("total"))
        if total <= 0:
            continue
        disks.append(_disk(str(storage.get("storage", "?")), "Proxmox", _int(storage.get("used")), total))
    return sorted(disks, key=lambda d: d["name"])


async def _nas() -> list[DiskUsage] | None:
    if not get_settings().truenas_url:
        return None
    async with truenas_session() as client:
        return nas_disks(await client.call("pool.query"))


async def _proxmox() -> list[DiskUsage] | None:
    settings = get_settings()
    if not settings.proxmox_url:
        return None
    body = await _pve_get(f"/nodes/{settings.proxmox_node}/storage")
    return proxmox_disks(body.get("data"))


async def collect_storage() -> StorageData | None:
    """The NAS pools, then the Proxmox guest storage. None when no source is configured or none answered. Never
    raises."""
    sources = {"NAS": _nas(), "Proxmox": _proxmox()}
    results = await asyncio.gather(*sources.values(), return_exceptions=True)
    disks: list[DiskUsage] = []
    missing: list[str] = []
    answered = False
    for source, result in zip(sources, results, strict=True):
        if isinstance(result, BaseException):
            if not isinstance(result, httpx.HTTPError | TruenasError | OSError | ValueError):
                logger.warning("Data storage: %s failed unexpectedly: %r", source, result)
            else:
                logger.warning("Data storage: %s did not answer: %s", source, type(result).__name__)
            missing.append(source)
        elif result is not None:
            answered = True
            disks += result
    if not answered:
        return None
    data = StorageData(disks=disks)
    if missing:
        data["missing"] = missing
    return data
