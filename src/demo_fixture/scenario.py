"""The made-up homelab the public demo answers from (docs/demo.md, "The fixture homelab").

Everything here is invented. Every value is a function of the clock, and every incident repeats on a fixed
schedule, so the history Prometheus and Loki store, and the answers the Proxmox, PBS and Grafana stub gives now,
always agree with each other. The exporter, the log generator, the stub and the demo system prompt all read this
module; none of them invents data of its own.

The incidents a visitor can find:

- ``immich-server`` runs out of memory every three hours (``RESTART_PERIOD``): it logs heap errors, turns
  unhealthy, is OOM-killed (exit code 137) and restarts. Gatus and the reverse proxy see it briefly fail.
- The nightly backup of the ``immich`` container fails: the freeze times out.
- The ``backups`` datastore is 87% full.
- The node exporter on ``home-assistant`` is down (its scrape answers 503).
- The ``tank`` pool's disks spin down overnight; the ``backup`` pool's disks spin up only for the backup window.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

MINUTE = 60
HOUR = 3600
DAY = 86400
WEEK = 7 * DAY
GIB = 1024**3
MIB = 1024**2
TIB = 1024**4

NODE = "pve"  # the Proxmox node name; its metrics carry hostname="proxmox"
NODE_HOSTNAME = "proxmox"
NODE_CORES = 16
NODE_MEMORY = 128 * GIB
NODE_ROOTFS = 100 * GIB
PVE_VERSION = "pve-manager/8.3.1/fb48e850ef9dde27"
KERNEL_VERSION = "Linux 6.8.12-4-pve #1 SMP PREEMPT_DYNAMIC PMX 6.8.12-4"

RESTART_PERIOD = 3 * HOUR  # immich-server's OOM cycle
RESTART_OFFSET = 37 * MINUTE  # it dies at hh:37 every third hour
UNHEALTHY_BEFORE = 10 * MINUTE  # its healthcheck fails for this long before each OOM kill
STARTING_AFTER = 2 * MINUTE  # and reports "starting" for this long after
RESTARTING_FOR = 45  # seconds the container is in state "restarting"

BACKUP_HOUR = 2  # nightly backups start at 02:00 UTC
FAILED_BACKUP = 110  # the guest whose backup fails every night
PBS_DATASTORE = "backups"
PBS_TOTAL = 4 * TIB
PBS_USED_FRACTION = 0.87


@dataclass(frozen=True)
class Guest:
    vmid: int
    name: str
    kind: str  # "qemu" or "lxc"
    cores: int
    memory: int  # bytes
    disk: int  # bytes
    running: bool
    cpu: float  # mean busy fraction
    memory_used: float  # mean fraction of memory in use


GUESTS: tuple[Guest, ...] = (
    Guest(100, "infra", "qemu", 4, 8 * GIB, 64 * GIB, True, 0.08, 0.55),
    Guest(101, "media", "qemu", 6, 16 * GIB, 128 * GIB, True, 0.22, 0.48),
    Guest(102, "truenas", "qemu", 4, 32 * GIB, 32 * GIB, True, 0.05, 0.71),
    Guest(103, "home-assistant", "qemu", 2, 4 * GIB, 32 * GIB, True, 0.04, 0.45),
    Guest(110, "immich", "lxc", 4, 8 * GIB, 48 * GIB, True, 0.15, 0.60),
    Guest(111, "prometheus", "lxc", 2, 4 * GIB, 40 * GIB, True, 0.10, 0.62),
    Guest(112, "documents", "lxc", 2, 4 * GIB, 24 * GIB, True, 0.03, 0.40),
    Guest(113, "old-wiki", "lxc", 1, 1 * GIB, 8 * GIB, False, 0.0, 0.0),
)

# Hosts that run node_exporter, in the order the prompt lists them. home-assistant's exporter is the one that is down.
NODE_EXPORTER_HOSTS: tuple[str, ...] = (
    NODE_HOSTNAME,
    "infra",
    "media",
    "truenas",
    "immich",
    "prometheus",
    "documents",
)
DOWN_EXPORTER_HOST = "home-assistant"


@dataclass(frozen=True)
class Container:
    host: str  # the guest it runs on
    name: str
    image: str
    version: str
    latest: str  # the newest tag the image registry offers
    healthcheck: bool
    log_every: int  # seconds between ordinary log lines


CONTAINERS: tuple[Container, ...] = (
    Container("infra", "traefik", "traefik", "v3.2.1", "v3.3.0", False, 20),
    Container("infra", "cloudflared", "cloudflare/cloudflared", "2024.12.1", "2024.12.1", False, 300),
    Container("infra", "gatus", "twinproduction/gatus", "v5.13.1", "v5.13.1", False, 120),
    Container("infra", "vaultwarden", "vaultwarden/server", "1.32.5", "1.32.5", True, 600),
    Container("media", "jellyfin", "jellyfin/jellyfin", "10.10.3", "10.10.3", True, 90),
    Container("media", "sonarr", "linuxserver/sonarr", "4.0.11", "4.0.11", False, 180),
    Container("media", "radarr", "linuxserver/radarr", "5.15.1", "5.16.3", False, 180),
    Container("media", "qbittorrent", "linuxserver/qbittorrent", "5.0.2", "5.0.2", False, 240),
    Container("immich", "immich-server", "ghcr.io/immich-app/immich-server", "v1.122.3", "v1.122.3", True, 30),
    Container(
        "immich",
        "immich-machine-learning",
        "ghcr.io/immich-app/immich-machine-learning",
        "v1.122.3",
        "v1.122.3",
        False,
        300,
    ),
    Container("immich", "immich-postgres", "tensorchord/pgvecto-rs", "pg16-v0.3.0", "pg16-v0.3.0", True, 120),
    Container("immich", "immich-redis", "redis", "7.4.1", "7.4.1", True, 600),
    Container("documents", "paperless", "paperless-ngx/paperless-ngx", "2.13.5", "2.13.5", True, 150),
    Container("documents", "paperless-redis", "redis", "7.4.1", "7.4.1", True, 600),
    Container("prometheus", "prometheus", "prom/prometheus", "v3.0.1", "v3.0.1", False, 120),
    Container("prometheus", "loki", "grafana/loki", "3.3.1", "3.3.1", False, 120),
    Container("prometheus", "grafana", "grafana/grafana", "11.4.0", "11.4.0", False, 180),
    Container("home-assistant", "homeassistant", "homeassistant/home-assistant", "2024.12.2", "2024.12.2", False, 60),
)

CRASHING = "immich-server"


@dataclass(frozen=True)
class Disk:
    wwn: str
    pool: str
    model: str
    size: int

    @property
    def device_id(self) -> str:
        return f"/dev/disk/by-id/wwn-0x{self.wwn}"


DISKS: tuple[Disk, ...] = (
    Disk("5000c500d1a2b3c4", "tank", "ST8000VN004", 8 * 10**12),
    Disk("5000c500d1a2b3c5", "tank", "ST8000VN004", 8 * 10**12),
    Disk("5000c500d1a2b3c6", "tank", "ST8000VN004", 8 * 10**12),
    Disk("5000c500d1a2b3c7", "tank", "ST8000VN004", 8 * 10**12),
    Disk("5000cca2e4f5a6b7", "backup", "WDC WD120EFBX", 12 * 10**12),
    Disk("5000cca2e4f5a6b8", "backup", "WDC WD120EFBX", 12 * 10**12),
)
TANK_STANDBY = (1 * HOUR, 7 * HOUR)  # UTC seconds of the day the tank disks are in standby
BACKUP_ACTIVE = (BACKUP_HOUR * HOUR, BACKUP_HOUR * HOUR + 45 * MINUTE)  # backup disks spin up only then


@dataclass(frozen=True)
class Share:
    host: str
    protocol: str
    mount: str


SHARES: tuple[Share, ...] = (
    Share("media", "nfs", "media_share"),
    Share("media", "nfs", "downloads"),
    Share("immich", "nfs", "photos"),
    Share("documents", "smb", "scans"),
)


@dataclass(frozen=True)
class Endpoint:
    group: str
    name: str
    url: str

    @property
    def key(self) -> str:
        return f"{self.group}_{self.name}".lower()


ENDPOINTS: tuple[Endpoint, ...] = (
    Endpoint("media", "jellyfin", "https://jellyfin.homelab.example/health"),
    Endpoint("photos", "immich", "https://immich.homelab.example/api/server/ping"),
    Endpoint("documents", "paperless", "https://docs.homelab.example/api/"),
    Endpoint("security", "vaultwarden", "https://vault.homelab.example/alive"),
    Endpoint("home", "home-assistant", "https://ha.homelab.example/"),
)


# --- The clock ---


def day_start(t: float) -> int:
    return int(t // DAY * DAY)


def week_start(t: float) -> int:
    """Monday 00:00 UTC of ``t``'s week (the epoch was a Thursday)."""
    return int((t + 3 * DAY) // WEEK * WEEK - 3 * DAY)


BOOT_PERIOD = 30 * DAY
BOOT_PHASE = 11 * DAY + 3 * HOUR  # where in each 30-day period the patch reboot falls


def month_boot(t: float, offset: int) -> int:
    """Hosts reboot once every 30 days (patching), staggered by ``offset`` seconds; the last boot at or before ``t``."""
    anchor = BOOT_PHASE + offset
    return int((t - anchor) // BOOT_PERIOD * BOOT_PERIOD + anchor)


def recreated_at(t: float, index: int) -> int:
    """Containers are recreated each Monday at 04:00 UTC (image updates), a few seconds apart."""
    created = week_start(t) + 4 * HOUR + 7 * index
    return created if created <= t else created - WEEK


# --- immich-server's OOM cycle ---


def last_restart(t: float) -> int:
    """The most recent OOM kill of immich-server at or before ``t``."""
    return int((t - RESTART_OFFSET) // RESTART_PERIOD * RESTART_PERIOD + RESTART_OFFSET)


def restarts_since_recreate(t: float) -> int:
    """immich-server's restart counter: OOM kills since this week's recreate (counters reset with the container)."""
    created = recreated_at(t, _container_index(CRASHING))
    first = last_restart(created) + RESTART_PERIOD
    return 0 if t < first else int((t - first) // RESTART_PERIOD) + 1


def crash_state(t: float) -> str:
    """immich-server's state: running, restarting; and health: healthy, unhealthy, starting."""
    since = t - last_restart(t)
    until = last_restart(t) + RESTART_PERIOD - t
    if since < RESTARTING_FOR:
        return "restarting"
    if since < STARTING_AFTER:
        return "starting"
    if until <= UNHEALTHY_BEFORE:
        return "unhealthy"
    return "healthy"


def immich_memory_fraction(t: float) -> float:
    """immich's memory climbs from 45% to 97% over each cycle, then drops when the server is killed."""
    return 0.45 + 0.52 * (t - last_restart(t)) / RESTART_PERIOD


def restart_times(start: float, end: float) -> list[int]:
    """Every OOM kill in [start, end)."""
    first = last_restart(start)
    if first < start:
        first += RESTART_PERIOD
    return list(range(int(first), int(end), RESTART_PERIOD))


# --- Load, as smooth functions of the clock ---


def busy(mean: float, t: float, phase: float = 0.0) -> float:
    """A busy fraction with a daily swing: highest in the European evening."""
    return max(0.0, mean * (1 + 0.5 * math.sin(2 * math.pi * (t / DAY - 0.55) + phase)))


def busy_seconds(mean: float, start: float, t: float, phase: float = 0.0) -> float:
    """The integral of ``busy`` from ``start`` to ``t``: a CPU counter whose rate is ``busy``."""

    def integral(x: float) -> float:
        w = 2 * math.pi / DAY
        return mean * (x - 0.5 / w * math.cos(w * x - 2 * math.pi * 0.55 + phase))

    return max(0.0, integral(t) - integral(start))


def host_busy(host: str) -> float:
    if host == NODE_HOSTNAME:
        return sum(g.cpu * g.cores for g in GUESTS if g.running) / NODE_CORES + 0.02
    return guest(host).cpu if host in GUEST_NAMES else 0.05


def guest(name: str) -> Guest:
    return next(g for g in GUESTS if g.name == name)


GUEST_NAMES = frozenset(g.name for g in GUESTS)


def guest_memory_fraction(g: Guest, t: float) -> float:
    if not g.running:
        return 0.0
    if g.name == "immich":
        return immich_memory_fraction(t)
    return g.memory_used * (1 + 0.04 * math.sin(2 * math.pi * t / DAY + g.vmid))


def node_memory_used(t: float) -> int:
    return int(sum(g.memory * guest_memory_fraction(g, t) for g in GUESTS) + 6 * GIB)


# --- Disks ---


def disk_state(disk: Disk, t: float) -> int:
    """disk_power_state: 0 standby, 6 active, 1 idle (the encoding disk_status.py reads)."""
    second = t - day_start(t)
    if disk.pool == "tank":
        if TANK_STANDBY[0] <= second < TANK_STANDBY[1]:
            return 0
        return 6 if int(t // (10 * MINUTE)) % 3 else 1
    return 6 if BACKUP_ACTIVE[0] <= second < BACKUP_ACTIVE[1] else 0


# --- Gatus and probes ---


def endpoint_up(endpoint: Endpoint, t: float) -> bool:
    """Gatus sees immich fail while its server restarts; every other endpoint is up."""
    return endpoint.name != "immich" or crash_state(t) not in ("restarting", "starting")


# --- Backups ---


def backup_time(g: Guest, night: int) -> int:
    """When guest ``g``'s backup ran on the night starting at day ``night`` (a day_start)."""
    return night + BACKUP_HOUR * HOUR + (g.vmid % 100) * 4 * MINUTE + g.vmid % 7 * 11


def backup_nights(t: float, count: int) -> list[int]:
    """The last ``count`` nights whose backup window has started, newest first."""
    today = day_start(t)
    latest = today if t >= today + BACKUP_HOUR * HOUR else today - DAY
    return [latest - i * DAY for i in range(count)]


BACKED_UP: tuple[Guest, ...] = tuple(g for g in GUESTS if g.running)


def last_good_backup(g: Guest, t: float) -> int | None:
    """The last successful backup: immich's last succeeded before it started failing a week ago."""
    nights = backup_nights(t, 1)
    if g.vmid == FAILED_BACKUP:
        return backup_time(g, nights[0] - 8 * DAY)
    ran = backup_time(g, nights[0])
    return ran if ran <= t else backup_time(g, nights[0] - DAY)


def _container_index(name: str) -> int:
    return next(i for i, c in enumerate(CONTAINERS) if c.name == name)


def container_index(name: str) -> int:
    return _container_index(name)
