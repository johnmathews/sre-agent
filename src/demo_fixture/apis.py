"""What the demo's Proxmox VE, Proxmox Backup Server and Grafana answer: pure functions of the scenario and a time.

The shapes are the ones the agent's tools read (src/agent/tools/proxmox.py, pbs.py, grafana_alerts.py,
grafana_dashboards.py); server.py wraps them in HTTP.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from src.demo_fixture import scenario as s

Json = dict[str, Any]


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- Proxmox VE ---


def pve_guests(kind: str, t: float) -> list[Json]:
    return [
        {
            "vmid": g.vmid,
            "name": g.name,
            "status": "running" if g.running else "stopped",
            "cpus": g.cores,
            "maxmem": g.memory,
            "mem": int(g.memory * s.guest_memory_fraction(g, t)),
            "maxdisk": g.disk,
            "cpu": round(s.busy(g.cpu, t), 4) if g.running else 0,
            "uptime": int(t - s.month_boot(t, 300 + g.vmid)) if g.running else 0,
        }
        for g in s.GUESTS
        if g.kind == kind
    ]


def pve_guest_config(kind: str, vmid: int) -> Json | None:
    g = next((g for g in s.GUESTS if g.kind == kind and g.vmid == vmid), None)
    if g is None:
        return None
    mac = f"BC:24:11:00:{g.vmid // 100:02X}:{g.vmid % 100:02X}"
    if kind == "qemu":
        config: Json = {
            "name": g.name,
            "cores": g.cores,
            "sockets": 1,
            "memory": str(g.memory // s.MIB),
            "cpu": "host",
            "numa": 0,
            "scsi0": f"local-lvm:vm-{g.vmid}-disk-0,iothread=1,size={g.disk // s.GIB}G",
            "scsihw": "virtio-scsi-single",
            "net0": f"virtio={mac},bridge=vmbr0,firewall=1",
            "boot": "order=scsi0",
            "onboot": 1,
            "agent": "1",
            "ostype": "l26",
            "machine": "q35",
            "bios": "ovmf",
            "efidisk0": f"local-lvm:vm-{g.vmid}-disk-1,efitype=4m,size=4M",
        }
        if g.name == "truenas":
            config["hostpci0"] = "0000:03:00.0,pcie=1"  # the HBA the NAS disks hang off
        return config
    lxc: Json = {
        "hostname": g.name,
        "cores": g.cores,
        "memory": g.memory // s.MIB,
        "swap": 512,
        "rootfs": f"local-lvm:vm-{g.vmid}-disk-0,size={g.disk // s.GIB}G",
        "net0": f"name=eth0,bridge=vmbr0,firewall=1,hwaddr={mac},ip=dhcp,type=veth",
        "onboot": 1 if g.running else 0,
        "ostype": "debian",
        "arch": "amd64",
        "unprivileged": 1,
        "features": "nesting=1",
    }
    if g.name == "immich":
        lxc["mp0"] = "/mnt/tank/photos,mp=/photos"
    return lxc


def pve_node_status(t: float) -> Json:
    used = s.node_memory_used(t)
    load = s.busy(s.host_busy(s.NODE_HOSTNAME), t) * s.NODE_CORES
    return {
        "cpu": round(s.busy(s.host_busy(s.NODE_HOSTNAME), t), 4),
        "memory": {"used": used, "total": s.NODE_MEMORY, "free": s.NODE_MEMORY - used},
        "rootfs": {"used": int(s.NODE_ROOTFS * 0.31), "total": s.NODE_ROOTFS},
        "uptime": int(t - s.month_boot(t, 0)),
        "loadavg": [f"{load:.2f}", f"{load * 0.95:.2f}", f"{load * 0.9:.2f}"],
        "pveversion": s.PVE_VERSION,
        "kversion": s.KERNEL_VERSION,
        "cpuinfo": {"cpus": s.NODE_CORES, "model": "AMD Ryzen 7 5700G with Radeon Graphics", "sockets": 1},
    }


def _vzdump_failure(vmid: int) -> str:
    return f"unable to freeze container {vmid}: timed out after 600s"


def pve_tasks(t: float, limit: int, errors_only: bool) -> list[Json]:
    tasks: list[Json] = []
    for night in s.backup_nights(t, 3):
        for g in s.BACKED_UP:
            start = s.backup_time(g, night)
            failed = g.vmid == s.FAILED_BACKUP
            end = start + (600 if failed else 95 + g.vmid % 9 * 40)
            if end > t:
                continue
            tasks.append(
                {
                    "upid": f"UPID:{s.NODE}:{start:08X}:vzdump:{g.vmid}:root@pam:",
                    "type": "vzdump",
                    "id": str(g.vmid),
                    "user": "root@pam",
                    "node": s.NODE,
                    "starttime": start,
                    "endtime": end,
                    "status": _vzdump_failure(g.vmid) if failed else "OK",
                }
            )
    tasks.sort(key=lambda task: -int(task["starttime"]))
    if errors_only:
        tasks = [task for task in tasks if task["status"] != "OK"]
    return tasks[:limit]


# --- Proxmox Backup Server ---


def pbs_datastores() -> list[Json]:
    used = int(s.PBS_TOTAL * s.PBS_USED_FRACTION)
    return [
        {
            "store": s.PBS_DATASTORE,
            "total": s.PBS_TOTAL,
            "used": used,
            "avail": s.PBS_TOTAL - used,
            "gc-status": {"last-run-state": "ok"},
        }
    ]


def pbs_groups(t: float) -> list[Json]:
    groups: list[Json] = []
    for g in s.BACKED_UP:
        last = s.last_good_backup(g, t)
        groups.append(
            {
                "backup-type": "vm" if g.kind == "qemu" else "ct",
                "backup-id": str(g.vmid),
                "backup-count": 14 if g.vmid != s.FAILED_BACKUP else 9,
                "last-backup": last,
                "owner": "root@pam",
                "comment": g.name,
            }
        )
    return groups


def pbs_tasks(t: float, limit: int, errors_only: bool) -> list[Json]:
    tasks: list[Json] = []
    for night in s.backup_nights(t, 3):
        for g in s.BACKED_UP:
            start = s.backup_time(g, night)
            failed = g.vmid == s.FAILED_BACKUP
            end = start + (600 if failed else 95 + g.vmid % 9 * 40)
            if end > t:
                continue
            kind = "vm" if g.kind == "qemu" else "ct"
            tasks.append(
                {
                    "upid": f"UPID:localhost:{start:08X}:backup:{kind}{g.vmid}:root@pam:",
                    "worker_type": "backup",
                    "worker_id": f"{s.PBS_DATASTORE}:{kind}/{g.vmid}",
                    "user": "root@pam",
                    "starttime": start,
                    "endtime": end,
                    "status": "connection error: the client closed the backup session" if failed else "OK",
                }
            )
        gc = night + 4 * s.HOUR
        if gc + 1800 <= t:
            tasks.append(
                {
                    "upid": f"UPID:localhost:{gc:08X}:garbage_collection:{s.PBS_DATASTORE}:root@pam:",
                    "worker_type": "garbage_collection",
                    "worker_id": s.PBS_DATASTORE,
                    "user": "root@pam",
                    "starttime": gc,
                    "endtime": gc + 1740,
                    "status": "OK",
                }
            )
    tasks.sort(key=lambda task: -int(task["starttime"]))
    if errors_only:
        tasks = [task for task in tasks if task["status"] != "OK"]
    return tasks[:limit]


# --- Grafana alerting ---

FOLDER = "Homelab"


@dataclass
class Rule:
    group: str
    name: str
    uid: str
    severity: str
    summary: str
    instances: list[tuple[Json, float]] = field(default_factory=list)  # (labels, active since) while firing

    @property
    def state(self) -> str:
        return "firing" if self.instances else "inactive"


def alert_rules(t: float) -> list[Rule]:
    restarted = s.restarts_since_recreate(t) > 0  # firing since the week's first OOM kill
    week_first = s.recreated_at(t, s.container_index(s.CRASHING))
    first_kill = s.last_restart(week_first) + s.RESTART_PERIOD
    crash = s.crash_state(t)
    immich_memory = s.immich_memory_fraction(t)
    failed_backup = s.backup_time(s.guest("immich"), s.backup_nights(t, 1)[0]) + 600
    target_down_since = s.day_start(t) - 2 * s.DAY + 14 * s.HOUR + 20 * s.MINUTE

    def labels(**extra: str) -> Json:
        return dict(extra)

    rules = [
        Rule(
            "containers",
            "ContainerRestarting",
            "c1rst",
            "warning",
            "A container restarted in the last 6 hours",
            [(labels(container_name=s.CRASHING, hostname="immich"), first_kill)] if restarted else [],
        ),
        Rule(
            "containers",
            "ContainerUnhealthy",
            "c2unh",
            "warning",
            "A container's healthcheck is failing",
            [
                (
                    labels(container_name=s.CRASHING, hostname="immich"),
                    s.last_restart(t) + s.RESTART_PERIOD - s.UNHEALTHY_BEFORE,
                )
            ]
            if crash == "unhealthy"
            else [],
        ),
        Rule(
            "containers",
            "ContainerImageOutdated",
            "c3img",
            "info",
            "A newer image tag is available",
            [
                (labels(container_name=c.name, hostname=c.host), s.week_start(t))
                for c in s.CONTAINERS
                if c.latest != c.version
            ],
        ),
        Rule("hosts", "HostHighCpu", "h1cpu", "warning", "Host CPU above 90% for 15 minutes"),
        Rule(
            "hosts",
            "HostMemoryHigh",
            "h2mem",
            "warning",
            "Host memory above 90%",
            [(labels(hostname="immich"), t - 60)] if immich_memory > 0.9 else [],
        ),
        Rule(
            "hosts",
            "TargetDown",
            "h3tgt",
            "warning",
            "A Prometheus scrape target is down",
            [
                (
                    labels(job="node_exporter", hostname=s.DOWN_EXPORTER_HOST, instance=f"{s.DOWN_EXPORTER_HOST}:9100"),
                    target_down_since,
                )
            ],
        ),
        Rule("storage", "DiskSmartErrors", "s1smt", "critical", "A disk reports SMART errors"),
        Rule(
            "storage",
            "PBSDatastoreAlmostFull",
            "s2pbs",
            "warning",
            "A backup datastore is over 85% full",
            [(labels(datastore=s.PBS_DATASTORE), s.week_start(t) - 3 * s.DAY)],
        ),
        Rule(
            "storage",
            "BackupFailed",
            "s3bkp",
            "critical",
            "The last backup of a guest failed",
            [(labels(vmid=str(s.FAILED_BACKUP), guest="immich"), failed_backup)] if failed_backup <= t else [],
        ),
        Rule(
            "uptime",
            "EndpointDown",
            "u1end",
            "critical",
            "A Gatus endpoint is failing",
            [(labels(endpoint="photos_immich"), s.last_restart(t))] if crash in ("restarting", "starting") else [],
        ),
    ]
    return rules


def grafana_rules(t: float) -> Json:
    groups: dict[str, list[Json]] = {}
    for rule in alert_rules(t):
        groups.setdefault(rule.group, []).append(
            {
                "type": "alerting",
                "name": rule.name,
                "uid": rule.uid,
                "state": rule.state,
                "health": "ok",
                "lastEvaluation": iso(t // 60 * 60),
                "lastError": "",
                "labels": {"severity": rule.severity},
                "annotations": {"summary": rule.summary},
                "alerts": [
                    {"state": "Alerting", "activeAt": iso(since), "labels": {"alertname": rule.name, **lbl}}
                    for lbl, since in rule.instances
                ],
            }
        )
    return {
        "status": "success",
        "data": {"groups": [{"name": name, "file": FOLDER, "rules": rules} for name, rules in groups.items()]},
    }


def grafana_alert_groups(t: float) -> list[Json]:
    alerts: list[Json] = []
    for rule in alert_rules(t):
        for lbl, since in rule.instances:
            alerts.append(
                {
                    "labels": {"alertname": rule.name, "severity": rule.severity, "grafana_folder": FOLDER, **lbl},
                    "annotations": {"summary": rule.summary},
                    "startsAt": iso(since),
                    "status": {"state": "active"},
                }
            )
    return [{"labels": {"grafana_folder": FOLDER}, "alerts": alerts}] if alerts else []


# --- Grafana dashboards ---


def _panel(pid: int, title: str, kind: str, expr: str, unit: str, legend: str = "") -> Json:
    return {
        "id": pid,
        "type": kind,
        "title": title,
        "datasource": {"type": "prometheus", "uid": "demo-prometheus"},
        "targets": [{"refId": "A", "expr": expr, "legendFormat": legend}],
        "fieldConfig": {
            "defaults": {
                "unit": unit,
                "thresholds": {"steps": [{"value": None, "color": "green"}, {"value": 80, "color": "red"}]},
            },
            "overrides": [],
        },
    }


DASHBOARDS: dict[str, Json] = {
    "homelab-overview": {
        "title": "Home Server",
        "uid": "homelab-overview",
        "tags": ["overview", "proxmox"],
        "refresh": "1m",
        "templating": {
            "list": [
                {
                    "name": "hostname",
                    "type": "query",
                    "query": "label_values(node_load1, hostname)",
                    "current": {"text": "All"},
                }
            ]
        },
        "panels": [
            _panel(1, "Guest CPU", "timeseries", "pve_cpu_usage_ratio * 100", "percent", "{{name}}"),
            _panel(
                2,
                "Guest memory",
                "timeseries",
                "pve_memory_usage_bytes / pve_memory_size_bytes * 100",
                "percent",
                "{{name}}",
            ),
            _panel(3, "Load (1m)", "timeseries", 'node_load1{hostname=~"$hostname"}', "short", "{{hostname}}"),
            _panel(
                4,
                "Root filesystem free",
                "bargauge",
                'node_filesystem_avail_bytes{mountpoint="/"} / node_filesystem_size_bytes{mountpoint="/"} * 100',
                "percent",
                "{{hostname}}",
            ),
            _panel(5, "Targets down", "stat", "count(up == 0) or vector(0)", "none"),
        ],
    },
    "containers": {
        "title": "Containers",
        "uid": "containers",
        "tags": ["docker"],
        "refresh": "30s",
        "templating": {"list": []},
        "panels": [
            _panel(1, "Container state", "table", 'container_state{job="container-status"}', "none"),
            _panel(
                2,
                "Restarts (24h)",
                "bargauge",
                'increase(container_restart_count{job="container-status"}[24h]) > 0',
                "none",
                "{{container_name}}",
            ),
            _panel(
                3, "Container memory", "timeseries", "container_memory_usage_bytes", "bytes", "{{hostname}}/{{name}}"
            ),
            _panel(4, "Outdated images", "table", 'container_image_info{status="outdated"}', "none"),
        ],
    },
    "storage-backups": {
        "title": "Storage and Backups",
        "uid": "storage-backups",
        "tags": ["storage", "pbs"],
        "refresh": "5m",
        "templating": {"list": []},
        "panels": [
            _panel(
                1, "HDD power state", "state-timeline", 'disk_power_state{type="hdd"}', "none", "{{pool}} {{device_id}}"
            ),
            _panel(
                2, "Share mounts", "stat", "share_drive_probe_state_enriched", "none", "{{hostname}} {{mount_name}}"
            ),
            _panel(3, "Endpoint checks", "stat", "gatus_results_endpoint_success", "none", "{{name}}"),
        ],
    },
}


def search_dashboards(query: str) -> list[Json]:
    q = query.lower()
    return [
        {
            "title": d["title"],
            "uid": uid,
            "folderTitle": FOLDER,
            "url": f"/d/{uid}",
            "tags": d["tags"],
            "type": "dash-db",
        }
        for uid, d in DASHBOARDS.items()
        if q in d["title"].lower() or q in uid or any(q in tag for tag in d["tags"])
    ]


def dashboard(uid: str) -> Json | None:
    found = DASHBOARDS.get(uid)
    return None if found is None else {"dashboard": found, "meta": {"folderTitle": FOLDER}}
