"""The fake exporters the demo Prometheus scrapes: one text exposition per scrape job, computed from the scenario.

``JOBS`` names each job's path on the fixture server. The demo Prometheus (demo/prometheus.yml) adds the target
labels (``hostname``, ``instance``) the way the real scrape configs do.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from src.demo_fixture import scenario as s

Labels = dict[str, str]


Sample = tuple[str, Labels, float]  # (metric name, labels, value)


class Exposition:
    """One scrape's samples, with HELP and TYPE per metric; renders the Prometheus text format."""

    def __init__(self) -> None:
        self.samples: list[Sample] = []
        self._meta: dict[str, tuple[str, str]] = {}

    def add(self, name: str, kind: str, help_text: str, samples: Iterable[tuple[Labels, float]]) -> None:
        self._meta.setdefault(name, (kind, help_text))
        self.samples.extend((name, labels, value) for labels, value in samples)

    def text(self) -> str:
        lines: list[str] = []
        written: set[str] = set()
        for name, labels, value in self.samples:
            if name not in written:
                written.add(name)
                kind, help_text = self._meta[name]
                lines += [f"# HELP {name} {help_text}", f"# TYPE {name} {kind}"]
            lines.append(sample_line(name, labels, value))
        return "\n".join(lines) + "\n"


def sample_line(name: str, labels: Labels, value: float, timestamp: float | None = None) -> str:
    rendered = ",".join(f'{k}="{_escape(v)}"' for k, v in labels.items())
    line = f"{name}{{{rendered}}} {_number(value)}" if rendered else f"{name} {_number(value)}"
    return line if timestamp is None else f"{line} {int(timestamp)}"


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else repr(float(value))


class ExporterDownError(Exception):
    """The scrape should fail, as a down exporter's would."""


# --- node_exporter, per host ---


def _host_memory(host: str) -> int:
    return s.NODE_MEMORY if host == s.NODE_HOSTNAME else s.guest(host).memory


def _host_cores(host: str) -> int:
    return s.NODE_CORES if host == s.NODE_HOSTNAME else s.guest(host).cores


def _host_memory_fraction(host: str, t: float) -> float:
    if host == s.NODE_HOSTNAME:
        return s.node_memory_used(t) / s.NODE_MEMORY
    return s.guest_memory_fraction(s.guest(host), t)


def node(host: str, t: float) -> Exposition:
    if host == s.DOWN_EXPORTER_HOST:
        raise ExporterDownError(host)
    if host not in s.NODE_EXPORTER_HOSTS:
        raise KeyError(host)
    index = s.NODE_EXPORTER_HOSTS.index(host)
    boot = s.month_boot(t, index * 97)
    mean = s.host_busy(host)
    out = Exposition()
    cpu: list[tuple[Labels, float]] = []
    for core in range(_host_cores(host)):
        phase = core * 0.3
        busy = s.busy_seconds(mean, boot, t, phase)
        idle = max(0.0, (t - boot) - busy)
        cpu += [
            ({"cpu": str(core), "mode": "idle"}, round(idle, 2)),
            ({"cpu": str(core), "mode": "user"}, round(busy * 0.7, 2)),
            ({"cpu": str(core), "mode": "system"}, round(busy * 0.25, 2)),
            ({"cpu": str(core), "mode": "iowait"}, round(busy * 0.05, 2)),
        ]
    out.add("node_cpu_seconds_total", "counter", "Seconds the CPUs spent in each mode.", cpu)
    out.add("node_boot_time_seconds", "gauge", "Node boot time, in unixtime.", [({}, boot)])
    out.add("node_time_seconds", "gauge", "System time in seconds since epoch (1970).", [({}, round(t, 3))])
    total = _host_memory(host)
    available = int(total * (1 - _host_memory_fraction(host, t)))
    out.add("node_memory_MemTotal_bytes", "gauge", "Memory information field MemTotal_bytes.", [({}, total)])
    out.add(
        "node_memory_MemAvailable_bytes", "gauge", "Memory information field MemAvailable_bytes.", [({}, available)]
    )
    load = s.busy(mean, t) * _host_cores(host)
    out.add("node_load1", "gauge", "1m load average.", [({}, round(load, 2))])
    out.add("node_load5", "gauge", "5m load average.", [({}, round(load * 0.95, 2))])
    out.add("node_load15", "gauge", "15m load average.", [({}, round(load * 0.9, 2))])
    size = s.NODE_ROOTFS if host == s.NODE_HOSTNAME else s.guest(host).disk
    used = 0.35 + 0.05 * index + (0.25 if host == "prometheus" else 0.0)
    fs: list[tuple[Labels, float, float]] = [
        ({"device": "/dev/sda1", "fstype": "ext4", "mountpoint": "/"}, size, size * (1 - used))
    ]
    if host == "media":
        fs.append(
            ({"device": "nas:/mnt/tank/media", "fstype": "nfs4", "mountpoint": "/mnt/media"}, 20 * s.TIB, 6 * s.TIB)
        )
    out.add("node_filesystem_size_bytes", "gauge", "Filesystem size in bytes.", [(lbl, sz) for lbl, sz, _ in fs])
    out.add(
        "node_filesystem_avail_bytes",
        "gauge",
        "Filesystem space available to non-root users in bytes.",
        [(lbl, int(av)) for lbl, _, av in fs],
    )
    rx_rate = 2_000_000 if host == "media" else 150_000
    out.add(
        "node_network_receive_bytes_total",
        "counter",
        "Network device statistic receive_bytes.",
        [({"device": "eth0"}, int(s.busy_seconds(rx_rate, boot, t)))],
    )
    out.add(
        "node_network_transmit_bytes_total",
        "counter",
        "Network device statistic transmit_bytes.",
        [({"device": "eth0"}, int(s.busy_seconds(rx_rate / 3, boot, t)))],
    )
    return out


# --- cadvisor, per host ---


def container_started(c: s.Container, t: float) -> int:
    created = s.recreated_at(t, s.container_index(c.name))
    if c.name == s.CRASHING:
        return max(created, s.last_restart(t) + s.RESTARTING_FOR)
    return created


def cadvisor(host: str, t: float) -> Exposition:
    here = [c for c in s.CONTAINERS if c.host == host]
    if not here:
        raise KeyError(host)
    out = Exposition()
    running = [c for c in here if not (c.name == s.CRASHING and s.crash_state(t) == "restarting")]
    out.add(
        "container_start_time_seconds",
        "gauge",
        "Start time of the container since unix epoch in seconds.",
        [({"name": c.name, "image": f"{c.image}:{c.version}"}, container_started(c, t)) for c in running],
    )
    out.add(
        "container_last_seen",
        "gauge",
        "Last time a container was seen by the exporter",
        [({"name": c.name, "image": f"{c.image}:{c.version}"}, int(t)) for c in running],
    )
    memory: list[tuple[Labels, float]] = []
    for c in running:
        if c.name == s.CRASHING:
            used = s.guest("immich").memory * (s.immich_memory_fraction(t) - 0.2)
        else:
            used = 120 * s.MIB + 37 * s.MIB * s.container_index(c.name)
        memory.append(({"name": c.name}, int(used)))
    out.add("container_memory_usage_bytes", "gauge", "Current memory usage in bytes.", memory)
    return out


# --- the container-status exporter (one, on infra) ---

_STATE = {"running": 1, "restarting": 4}
_HEALTH = {"healthy": 1, "unhealthy": 2, "starting": 3}


def _exported_hostname(c: s.Container) -> str:
    return f"{c.host} {'vm' if s.guest(c.host).kind == 'qemu' else 'lxc'}"


def containers(t: float) -> Exposition:
    out = Exposition()
    state: list[tuple[Labels, float]] = []
    health: list[tuple[Labels, float]] = []
    restarts: list[tuple[Labels, float]] = []
    outdated: list[tuple[Labels, float]] = []
    info: list[tuple[Labels, float]] = []
    for c in s.CONTAINERS:
        key = {"exported_hostname": _exported_hostname(c), "container_name": c.name}
        crash = s.crash_state(t) if c.name == s.CRASHING else "healthy"
        state.append(({**key, "image": f"{c.image}:{c.version}"}, _STATE.get(crash, 1)))
        health.append((key, _HEALTH.get(crash, 1) if c.healthcheck else 0))
        restarts.append((key, s.restarts_since_recreate(t) if c.name == s.CRASHING else 0))
        outdated.append((key, 1 if c.latest != c.version else 0))
        status = "outdated" if c.latest != c.version else "current"
        info.append(({**key, "status": status, "current_version": c.version, "available_version": c.latest}, 1))
    out.add(
        "container_state", "gauge", "0 exited, 1 running, 2 paused, 3 created, 4 restarting, 5 dead, 6 unknown.", state
    )
    out.add("container_health", "gauge", "0 none, 1 healthy, 2 unhealthy, 3 starting.", health)
    out.add("container_restart_count", "counter", "Restarts since the container was created.", restarts)
    out.add("container_image_outdated", "gauge", "1 when the registry has a newer tag.", outdated)
    out.add("container_image_info", "gauge", "Image versions, as labels.", info)
    out.add(
        "portainer_exporter_last_scrape_timestamp",
        "gauge",
        "When the exporter last collected.",
        [({}, int(t // 30 * 30))],
    )
    return out


# --- Proxmox (prometheus-pve-exporter) ---


def pve(t: float) -> Exposition:
    out = Exposition()
    info: list[tuple[Labels, float]] = []
    up: list[tuple[Labels, float]] = []
    cpu: list[tuple[Labels, float]] = []
    mem: list[tuple[Labels, float]] = []
    mem_size: list[tuple[Labels, float]] = []
    disk: list[tuple[Labels, float]] = []
    uptime: list[tuple[Labels, float]] = []
    for g in s.GUESTS:
        ident = {"id": f"{g.kind}/{g.vmid}", "name": g.name, "node": s.NODE}
        info.append(({**ident, "type": g.kind, "status": "running" if g.running else "stopped"}, 1))
        up.append((ident, 1 if g.running else 0))
        cpu.append((ident, round(s.busy(g.cpu, t), 4) if g.running else 0))
        mem.append((ident, int(g.memory * s.guest_memory_fraction(g, t))))
        mem_size.append((ident, g.memory))
        disk.append((ident, int(g.disk * (0.3 + g.vmid % 7 * 0.08))))
        boot = s.month_boot(t, 300 + g.vmid)
        uptime.append((ident, int(t - boot) if g.running else 0))
    node = {"id": f"node/{s.NODE}", "name": s.NODE, "node": s.NODE}
    up.append((node, 1))
    cpu.append((node, round(s.busy(s.host_busy(s.NODE_HOSTNAME), t), 4)))
    mem.append((node, s.node_memory_used(t)))
    mem_size.append((node, s.NODE_MEMORY))
    uptime.append((node, int(t - s.month_boot(t, 0))))
    out.add("pve_guest_info", "gauge", "VM/CT info", info)
    out.add("pve_up", "gauge", "Node/VM/CT-Status is online/running", up)
    out.add("pve_cpu_usage_ratio", "gauge", "CPU utilization", cpu)
    out.add("pve_memory_usage_bytes", "gauge", "Used memory in bytes", mem)
    out.add("pve_memory_size_bytes", "gauge", "Number of available memory in bytes", mem_size)
    out.add("pve_disk_usage_bytes", "gauge", "Used disk space in bytes", disk)
    out.add("pve_uptime_seconds", "gauge", "Number of seconds since the last boot", uptime)
    return out


# --- disk-status-exporter (on truenas) ---


def disks(t: float) -> Exposition:
    out = Exposition()
    labels = [({"device_id": d.device_id, "type": "hdd", "pool": d.pool}, d) for d in s.DISKS]
    out.add(
        "disk_power_state",
        "gauge",
        "-2 error, -1 unknown, 0 standby, 1 idle, 2 active_or_idle, 6 active, 7 sleep.",
        [(lbl, s.disk_state(d, t)) for lbl, d in labels],
    )
    out.add(
        "disk_info", "gauge", "Disk model and pool, as labels.", [({**lbl, "model": d.model}, 1) for lbl, d in labels]
    )
    return out


# --- Gatus, blackbox probes and share probes ---


def gatus(t: float) -> Exposition:
    out = Exposition()
    out.add(
        "gatus_results_endpoint_success",
        "gauge",
        "Whether the last check of the endpoint succeeded.",
        [
            ({"key": e.key, "name": e.name, "group": e.group, "type": "HTTP"}, 1 if s.endpoint_up(e, t) else 0)
            for e in s.ENDPOINTS
        ],
    )
    return out


def blackbox(t: float) -> Exposition:
    out = Exposition()
    out.add(
        "probe_success",
        "gauge",
        "Whether the probe succeeded.",
        [({"instance": e.url, "job": "blackbox"}, 1 if s.endpoint_up(e, t) else 0) for e in s.ENDPOINTS],
    )
    return out


def shares(t: float) -> Exposition:
    out = Exposition()
    out.add(
        "share_drive_probe_state_enriched",
        "gauge",
        "1 mounted and readable, 0 failed, -1 unknown.",
        [({"hostname": sh.host, "protocol": sh.protocol, "mount_name": sh.mount}, 1) for sh in s.SHARES],
    )
    return out


# Scrape path -> renderer. Per-host jobs take ?host=.
JOBS: dict[str, Callable[[float], Exposition]] = {
    "containers": containers,
    "pve": pve,
    "disks": disks,
    "gatus": gatus,
    "blackbox": blackbox,
    "shares": shares,
}
HOST_JOBS: dict[str, Callable[[str, float], Exposition]] = {"node": node, "cadvisor": cadvisor}
