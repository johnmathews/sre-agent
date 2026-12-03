"""The demo Prometheus's scrape targets, its config, and the history it is backfilled with on first start.

``TARGETS`` is the one list: ``prometheus_yml()`` renders demo/prometheus.yml from it (a test keeps the file in
step), and ``backfill()`` writes the same series, with the same target labels, for the past days in OpenMetrics,
so a fresh demo Prometheus answers questions about yesterday too (``promtool tsdb create-blocks-from openmetrics``).

    uv run python -m src.demo_fixture.targets > demo/prometheus.yml
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field

from src.demo_fixture import exporter
from src.demo_fixture import scenario as s

FIXTURE_ADDRESS = "fixture:8091"  # the fixture's scrape port on the demo network (create_scrape_app)

BACKFILL_HOURS = 48
BACKFILL_DISK_HOURS = 7 * 24  # hdd_power_status looks back up to a week
BACKFILL_STEP = 120  # seconds between backfilled samples


@dataclass(frozen=True)
class Target:
    job: str
    path: str  # the fixture's scrape path
    labels: dict[str, str] = field(default_factory=dict)  # target labels, as in static_configs
    host: str = ""  # the ?host= parameter of a per-host job
    honor_labels: bool = False
    interval: int = 15

    def render(self, t: float) -> exporter.Exposition:
        """The scrape at time ``t``; raises ``ExporterDownError`` for the target that is down."""
        name = self.path.rsplit("/", 1)[-1]
        if self.host:
            return exporter.HOST_JOBS[name](self.host, t)
        return exporter.JOBS[name](t)


def _per_host(job: str, path: str, port: int, hosts: tuple[str, ...]) -> list[Target]:
    return [Target(job, path, {"hostname": h, "instance": f"{h}:{port}"}, host=h) for h in hosts]


CADVISOR_HOSTS = tuple(dict.fromkeys(c.host for c in s.CONTAINERS))

TARGETS: tuple[Target, ...] = (
    *_per_host("node_exporter", "/metrics/node", 9100, (*s.NODE_EXPORTER_HOSTS, s.DOWN_EXPORTER_HOST)),
    *_per_host("cadvisor", "/metrics/cadvisor", 8080, CADVISOR_HOSTS),
    Target("container-status", "/metrics/containers", {"hostname": "infra", "instance": "infra:9105"}, interval=30),
    Target("pve", "/metrics/pve", {"hostname": s.NODE_HOSTNAME, "instance": f"{s.NODE_HOSTNAME}:9221"}),
    Target("disk-status", "/metrics/disks", {"hostname": "truenas", "instance": "truenas:9635"}),
    Target("gatus", "/metrics/gatus", {"hostname": "infra", "instance": "infra:8081"}),
    # Each probe sets its own instance (the URL) and job, as blackbox_exporter's multi-target pattern gives.
    Target("blackbox", "/metrics/blackbox", {"hostname": "infra", "instance": "infra:9115"}, honor_labels=True),
    Target("share-drive", "/metrics/shares", {"instance": "infra:9110"}),
)


def prometheus_yml() -> str:
    lines = [
        '# The public demo\'s Prometheus (docs/demo.md, "The fixture homelab"). Generated from',
        "# src/demo_fixture/targets.py: uv run python -m src.demo_fixture.targets > demo/prometheus.yml",
        "# Every target is the fixture server, which serves made-up metrics; nothing real is scraped.",
        "global:",
        "  scrape_interval: 15s",
        "  scrape_timeout: 10s",
        "  evaluation_interval: 1m",
        "",
        "scrape_configs:",
    ]
    jobs: dict[str, list[Target]] = {}
    for target in TARGETS:
        jobs.setdefault(target.job, []).append(target)
    for job, targets in jobs.items():
        first = targets[0]
        lines += [f"  - job_name: {job}", f"    metrics_path: {first.path}"]
        if first.interval != 15:
            lines.append(f"    scrape_interval: {first.interval}s")
        if first.honor_labels:
            lines.append("    honor_labels: true")
        lines.append("    static_configs:")
        for target in targets:
            labels = dict(target.labels)
            if target.host:
                labels = {"__param_host": target.host, **labels}
            rendered = ", ".join(f'{k}: "{v}"' for k, v in labels.items())
            lines += [f"      - targets: [{FIXTURE_ADDRESS}]", f"        labels: {{{rendered}}}"]
        lines.append("")
    return "\n".join(lines)


def _series_labels(target: Target, labels: exporter.Labels) -> exporter.Labels:
    """The labels Prometheus stores: the target's job and labels, then the sample's (``honor_labels`` decides)."""
    base = {"job": target.job, **target.labels}
    if target.honor_labels:
        return {**base, **labels}
    return {**base, **{(f"exported_{k}" if k in base else k): v for k, v in labels.items()}}


def backfill(end: float) -> Iterator[str]:
    """OpenMetrics lines for the history before ``end``: every target at ``BACKFILL_STEP``, ``up`` included.

    Lines come one time step at a time; ``promtool tsdb create-blocks-from openmetrics`` accepts that order.
    """
    end = int(end // BACKFILL_STEP * BACKFILL_STEP)
    start = end - BACKFILL_DISK_HOURS * s.HOUR
    recent = end - BACKFILL_HOURS * s.HOUR
    for t in range(start, end, BACKFILL_STEP):
        for target in TARGETS:
            if t < recent and target.job != "disk-status":
                continue
            up_labels = {"job": target.job, **target.labels}
            try:
                scrape = target.render(t)
            except exporter.ExporterDownError:
                yield exporter.sample_line("up", up_labels, 0, t)
                continue
            yield exporter.sample_line("up", up_labels, 1, t)
            for name, labels, value in scrape.samples:
                yield exporter.sample_line(name, _series_labels(target, labels), value, t)
    yield "# EOF"


if __name__ == "__main__":
    print(prometheus_yml(), end="")
