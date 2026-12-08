"""The demo homelab's logs, computed from the scenario, and the loop that pushes them to the demo Loki.

Every stream carries the four labels the agent's Loki tools use: ``hostname``, ``service_name``, ``container`` and
``detected_level``. Docker lifecycle events go in ``service_name="docker-events"`` as Docker's own event JSON.
Lines are a function of their timestamp, so pushing a range twice writes the same entries (Loki drops the
duplicates), and a restart of the fixture can backfill without doubling anything.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict
from collections.abc import Iterator

import httpx

from src.demo_fixture import scenario as s

logger = logging.getLogger(__name__)

StreamKey = tuple[tuple[str, str], ...]
Entry = tuple[int, str]  # (timestamp in ns, line)

BACKFILL_SECONDS = 6 * s.HOUR
PUSH_EVERY_SECONDS = 15
PUSH_CHUNK_SECONDS = 10 * s.MINUTE

_ORDINARY: dict[str, tuple[str, ...]] = {
    "traefik": (
        '"GET /api/assets/thumbnail HTTP/2.0" 200 18234 "photos@docker" 41ms',
        '"GET /web/index.html HTTP/2.0" 200 9120 "jellyfin@docker" 12ms',
        '"POST /api/documents/post_document/ HTTP/2.0" 200 311 "paperless@docker" 230ms',
        '"GET /alive HTTP/2.0" 200 2 "vaultwarden@docker" 3ms',
    ),
    "syncthing": ('INFO: Completed initial scan of sendreceive folder "Documents"', "INFO: Device connected"),
    "gatus": ("[watchdog] All endpoints healthy",),
    "vaultwarden": ("[vaultwarden::api::notifications] Accepted websocket connection",),
    "jellyfin": (
        "[INF] Playback stopped reported by app Jellyfin Web",
        "[INF] Scheduled task Scan Media Library completed",
    ),
    "sonarr": ("[Info] RssSyncService: RSS Sync Completed. Reports found: 34, Reports grabbed: 0",),
    "radarr": ("[Info] RssSyncService: RSS Sync Completed. Reports found: 51, Reports grabbed: 1",),
    "qbittorrent": ("(N) Torrent finished downloading",),
    "immich-server": (
        "[Nest] 7  - LOG [Api:LoggingInterceptor] GET /api/server/ping 200 1.2ms",
        "[Nest] 7  - LOG [Microservices:JobService] Job thumbnailGeneration finished",
        "[Nest] 7  - LOG [Api:LoggingInterceptor] GET /api/timeline/buckets 200 88ms",
    ),
    "immich-machine-learning": ("[INFO] Loaded model ViT-B-32__openai",),
    "immich-postgres": ("LOG:  checkpoint complete: wrote 412 buffers (2.5%)",),
    "immich-redis": ("1:M * Background saving terminated with success",),
    "paperless": (
        "[INFO] [paperless.consumer] Consuming scan_0412.pdf",
        "[INFO] [celery.worker] Task index_optimize succeeded",
    ),
    "paperless-redis": ("1:M * DB saved on disk",),
    "prometheus": ('level=INFO source=compact.go msg="write block" duration=812ms',),
    "loki": ('level=info caller=table_manager.go msg="uploading tables"',),
    "grafana": ('logger=cleanup level=info msg="Completed cleanup jobs" duration=21ms',),
    "homeassistant": ("INFO (MainThread) [homeassistant.components.automation] Executing Lights off at sunrise",),
}


def _key(host: str, service: str, level: str, container: str | None = None) -> StreamKey:
    return (
        ("container", container if container is not None else service),
        ("detected_level", level),
        ("hostname", host),
        ("service_name", service),
    )


def _ticks(start: float, end: float, every: int, offset: int) -> Iterator[int]:
    first = int((start - offset) // every * every + offset)
    if first < start:
        first += every
    return iter(range(first, int(end), every))


def _ns(t: float) -> int:
    return int(t * 1_000_000_000)


def _docker_event(c: s.Container, action: str, t: int, exit_code: str | None = None) -> str:
    attributes = {"name": c.name, "image": f"{c.image}:{c.version}", "com.docker.compose.service": c.name}
    if exit_code is not None:
        attributes["exitCode"] = exit_code
    return json.dumps(
        {
            "status": action,
            "from": f"{c.image}:{c.version}",
            "Type": "container",
            "Action": action,
            "Actor": {"ID": f"{s.container_index(c.name):02x}" * 32, "Attributes": attributes},
            "scope": "local",
            "time": t,
            "timeNano": _ns(t),
        },
        separators=(",", ":"),
    )


def entries(start: float, end: float) -> dict[StreamKey, list[Entry]]:
    """Every log line in [start, end), by stream, oldest first."""
    out: dict[StreamKey, list[Entry]] = defaultdict(list)

    def add(key: StreamKey, t: float, line: str) -> None:
        if start <= t < end:
            out[key].append((_ns(t), line))

    for c in s.CONTAINERS:
        lines = _ORDINARY[c.name]
        offset = s.container_index(c.name) * 3
        for t in _ticks(start, end, c.log_every, offset):
            if c.name == s.CRASHING and s.crash_state(t) == "restarting":
                continue
            add(_key(c.host, c.name, "info"), t, lines[(t // c.log_every) % len(lines)])
        # The weekly recreate: stop and start for every container.
        created = s.recreated_at(end, s.container_index(c.name))
        for at in (created - s.WEEK, created):
            add(_key(c.host, "docker-events", "info", "docker-events"), at - 2, _docker_event(c, "stop", at - 2))
            add(_key(c.host, "docker-events", "info", "docker-events"), at, _docker_event(c, "start", at))

    crashing = s.CONTAINERS[s.container_index(s.CRASHING)]
    for killed in s.restart_times(start - s.RESTART_PERIOD, end + s.RESTART_PERIOD):
        server_warn = _key("immich", s.CRASHING, "warn")
        server_error = _key("immich", s.CRASHING, "error")
        for lag_at in range(killed - s.UNHEALTHY_BEFORE, killed - 60, 90):
            lag = 800 + (killed - lag_at) % 7 * 150
            add(server_warn, lag_at, f"[Nest] 7  - WARN [Api:EventLoopMonitor] Event loop lag {lag}ms, heap at 97%")
        add(
            server_error,
            killed - 20,
            "<--- Last few GCs --->  Mark-Compact (reduce) 1891.2 (2051.0) -> 1890.9 (2051.0) MB",
        )
        add(
            server_error,
            killed - 5,
            "FATAL ERROR: Reached heap limit Allocation failed - JavaScript heap out of memory",
        )
        events = _key("immich", "docker-events", "info", "docker-events")
        add(events, killed - 1, _docker_event(crashing, "oom", killed - 1))
        add(events, killed, _docker_event(crashing, "die", killed, exit_code="137"))
        add(events, killed + s.RESTARTING_FOR, _docker_event(crashing, "start", killed + s.RESTARTING_FOR))
        add(
            _key("immich", s.CRASHING, "info"),
            killed + s.RESTARTING_FOR + 9,
            "[Nest] 7  - LOG [Api:Bootstrap] Immich Server is listening on http://[::1]:2283 [v1.122.3] [production]",
        )
        for gap in range(0, s.STARTING_AFTER, 20):
            add(
                _key("infra", "traefik", "error"),
                killed + gap + 3,
                'level=error msg="502 Bad Gateway" error="dial tcp: connect: connection refused" '
                "routerName=photos@docker",
            )
        add(
            _key("infra", "gatus", "warn"),
            killed + 30,
            "[watchdog] Endpoint photos/immich failed: status 502, expected 200",
        )

    for night in s.backup_nights(end, 2):
        for g in s.BACKED_UP:
            at = s.backup_time(g, night)
            if g.vmid == s.FAILED_BACKUP:
                add(_key(s.NODE_HOSTNAME, "vzdump", "info"), at, f"INFO: Starting Backup of VM {g.vmid} (lxc)")
                add(
                    _key(s.NODE_HOSTNAME, "vzdump", "error"),
                    at + 600,
                    f"ERROR: Backup of VM {g.vmid} failed - unable to freeze container {g.vmid}: timed out after 600s",
                )
            else:
                add(_key(s.NODE_HOSTNAME, "vzdump", "info"), at, f"INFO: Finished Backup of VM {g.vmid} ({g.kind})")

    for key in out:
        out[key].sort()
    return dict(out)


def push_body(streams: dict[StreamKey, list[Entry]]) -> dict[str, object]:
    return {
        "streams": [
            {"stream": dict(key), "values": [[str(ns), line] for ns, line in values]}
            for key, values in streams.items()
            if values
        ]
    }


# Loki answers 400 for entries older than it will take: "too far behind" the newest entry in their stream, or
# "too old" for reject_old_samples. After a restart the six-hour backfill overlaps what the last run already
# wrote, so its oldest chunks get that answer. Loki still stores the rest of the request, so the chunk is done.
# Raising instead kept the pusher retrying the same oldest chunk, and no new lines reached the demo until Loki
# had flushed those streams, up to an hour later.
_TOO_OLD = ("too far behind", "too old")


def _rejected_as_too_old(response: httpx.Response) -> bool:
    return response.status_code == 400 and any(reason in response.text for reason in _TOO_OLD)


async def push_range(client: httpx.AsyncClient, loki_url: str, start: float, end: float) -> int:
    """Push [start, end) to Loki in chunks; return the number of lines sent."""
    sent = 0
    too_old = 0
    at = start
    while at < end:
        upto = min(end, at + PUSH_CHUNK_SECONDS)
        streams = entries(at, upto)
        if streams:
            response = await client.post(f"{loki_url}/loki/api/v1/push", json=push_body(streams))
            if _rejected_as_too_old(response):
                too_old += 1
            else:
                response.raise_for_status()
            sent += sum(len(v) for v in streams.values())
        at = upto
    if too_old:
        logger.info("Loki refused old entries in %d demo log chunks; it already holds newer lines for them", too_old)
    return sent


async def run_pusher(loki_url: str) -> None:
    """Backfill the last six hours, then push every 15 seconds. Errors are logged and retried, never fatal."""
    last = time.time() - BACKFILL_SECONDS
    async with httpx.AsyncClient(timeout=30) as client:
        while True:
            now = time.time()
            try:
                sent = await push_range(client, loki_url, last, now)
                logger.debug("Pushed %d demo log lines", sent)
                last = now
            except httpx.HTTPError as exc:
                logger.warning("Pushing demo logs to Loki failed, will retry: %s", exc)
            await asyncio.sleep(PUSH_EVERY_SECONDS)
