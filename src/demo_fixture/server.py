"""The fixture server: the one host the public demo may reach (docs/demo.md, "The fixture homelab").

Two apps, on two ports:

- ``create_app`` (``DEMO_FIXTURE_URL``, port 8090) is what the demo agent's tools call.
  ``/proxmox/api2/json/...``, ``/pbs/api2/json/...`` and ``/grafana/api/...`` answer from ``apis``.
  ``/prometheus/api/v1/...`` and ``/loki/loki/api/v1/...`` pass GET requests for a short list of read-only paths to
  the demo Prometheus and Loki, within ``check_query``'s limits, so the agent sees one host. Nothing else is
  forwarded: no writes, no admin paths.
- ``create_scrape_app`` (port 8091) serves the made-up metrics the demo Prometheus scrapes (``/metrics/<job>``) and
  the history it loads on first start (``/backfill``). The agent's outbound guard allows only the first port, so no
  demo tool can reach these.

It holds no secret and reaches nothing but the demo Prometheus and Loki given to ``create_app``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from datetime import datetime
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

from src.demo_fixture import apis, exporter, logs, targets
from src.demo_fixture import scenario as s

logger = logging.getLogger(__name__)

Clock = Callable[[], float]

# Read-only API paths forwarded upstream; anything else under the prefix is 404. api/v1/targets is what
# scrape_targets reads; its scrape URLs name only the fixture's scrape port.
PROMETHEUS_PATHS = (
    "api/v1/query",
    "api/v1/query_range",
    "api/v1/series",
    "api/v1/labels",
    "api/v1/label/",
    "api/v1/metadata",
    "api/v1/targets",
)
LOKI_PATHS = (
    "loki/api/v1/query",
    "loki/api/v1/query_range",
    "loki/api/v1/labels",
    "loki/api/v1/label/",
    "loki/api/v1/series",
)
_FORWARD_HEADERS = ("content-type",)

# Limits on what the proxy forwards, below the tools' own (15 s timeout, 1000 log lines, 11000 points).
MAX_RANGE_SECONDS = 8 * s.DAY  # the demo keeps 7 days
MAX_POINTS = 11000
MAX_LOG_LINES = 1000
UPSTREAM_TIMEOUT_SECONDS = 12.0
MAX_REPLY_BYTES = 4 * 1024 * 1024

_DURATION = re.compile(r"^(\d+(?:\.\d+)?)(ms|s|m|h|d|w)?$")
_UNIT_SECONDS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800, None: 1}


class QueryRefusedError(ValueError):
    """A forwarded query is outside the demo's limits; the message says which."""


def _allowed(path: str, allowed: tuple[str, ...]) -> bool:
    """``path`` is one of ``allowed``, or under one ending in ``/``; never a path that climbs out with ``..``."""
    if ".." in path.split("/"):
        return False
    return any(path == prefix or (prefix.endswith("/") and path.startswith(prefix)) for prefix in allowed)


def _seconds(value: str, name: str) -> float:
    """A time parameter as epoch seconds: Unix seconds, Loki's nanoseconds, or RFC 3339."""
    try:
        number = float(value)
    except ValueError:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            raise QueryRefusedError(f"{name} must be a Unix time or RFC 3339") from None
    return number / 1e9 if number > 1e12 else number


def _step_seconds(value: str) -> float:
    match = _DURATION.match(value.strip())
    if not match:
        raise QueryRefusedError("step must be a number of seconds or a duration such as 60s or 5m")
    seconds = float(match.group(1)) * _UNIT_SECONDS[match.group(2)]
    if seconds <= 0:
        raise QueryRefusedError("step must be positive")
    return seconds


def single_values(items: list[tuple[str, str]]) -> dict[str, str]:
    """The parameters as a dict, refusing a repeated name: the check and the backend must read the same value."""
    params: dict[str, str] = {}
    for name, value in items:
        if name in params:
            raise QueryRefusedError(f"give {name} once")
        params[name] = value
    return params


def check_query(params: Mapping[str, str], now: float) -> None:
    """Refuse a Prometheus or Loki read outside the demo's limits (``QueryRefusedError``); otherwise return."""
    if "start" in params:
        start = _seconds(params["start"], "start")
        end = _seconds(params["end"], "end") if "end" in params else now
        if end < start:
            raise QueryRefusedError("end is before start")
        span = end - start
        if span > MAX_RANGE_SECONDS:
            raise QueryRefusedError("the demo keeps 7 days of data: ask for 8 days or less")
        if "step" in params and span / _step_seconds(params["step"]) > MAX_POINTS:
            raise QueryRefusedError(f"too many points: make the step larger (at most {MAX_POINTS} points)")
    elif "end" in params:
        _seconds(params["end"], "end")
    if "limit" in params:
        try:
            limit = int(params["limit"])
        except ValueError:
            raise QueryRefusedError("limit must be a whole number") from None
        if not 1 <= limit <= MAX_LOG_LINES:
            raise QueryRefusedError(f"limit must be between 1 and {MAX_LOG_LINES}")


def create_app(
    prometheus_upstream: str = "",
    loki_upstream: str = "",
    clock: Clock = time.time,
    push_logs: bool = False,
    upstream_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """The app the demo agent calls. ``push_logs`` starts the Loki log pusher (``logs.run_pusher``) with it."""

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        pusher: asyncio.Task[None] | None = None
        if push_logs and loki_upstream:
            pusher = asyncio.create_task(logs.run_pusher(loki_upstream))
        async with httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT_SECONDS, transport=upstream_transport) as client:
            app.state.upstream = client
            yield
        if pusher is not None:
            pusher.cancel()

    app = FastAPI(title="sre-agent demo fixture", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    # --- Proxmox VE ---

    def _node(node: str) -> None:
        if node != s.NODE:
            raise HTTPException(500, f"hostname lookup '{node}' failed - failed to get address info")

    @app.get("/proxmox/api2/json/nodes/{node}/status")
    async def pve_status(node: str) -> dict[str, Any]:
        _node(node)
        return {"data": apis.pve_node_status(clock())}

    @app.get("/proxmox/api2/json/nodes/{node}/tasks")
    async def pve_tasks(node: str, limit: int = 50, errors: int = 0) -> dict[str, Any]:
        _node(node)
        return {"data": apis.pve_tasks(clock(), limit, bool(errors))}

    @app.get("/proxmox/api2/json/nodes/{node}/{kind}")
    async def pve_list(node: str, kind: str) -> dict[str, Any]:
        _node(node)
        if kind not in ("qemu", "lxc"):
            raise HTTPException(404)
        return {"data": apis.pve_guests(kind, clock())}

    @app.get("/proxmox/api2/json/nodes/{node}/{kind}/{vmid}/config")
    async def pve_config(node: str, kind: str, vmid: int) -> dict[str, Any]:
        _node(node)
        config = apis.pve_guest_config(kind, vmid)
        if config is None:
            raise HTTPException(500, f"Configuration file 'nodes/{node}/{kind}/{vmid}.conf' does not exist")
        return {"data": config}

    # --- Proxmox Backup Server ---

    @app.get("/pbs/api2/json/status/datastore-usage")
    async def pbs_usage() -> dict[str, Any]:
        return {"data": apis.pbs_datastores()}

    @app.get("/pbs/api2/json/admin/datastore/{store}/groups")
    async def pbs_groups(store: str) -> dict[str, Any]:
        if store != s.PBS_DATASTORE:
            raise HTTPException(404, f"no such datastore '{store}'")
        return {"data": apis.pbs_groups(clock())}

    @app.get("/pbs/api2/json/nodes/{node}/tasks")
    async def pbs_tasks(node: str, limit: int = 50, errors: int = 0) -> dict[str, Any]:
        return {"data": apis.pbs_tasks(clock(), limit, bool(errors))}

    # --- Grafana ---

    @app.get("/grafana/api/alertmanager/grafana/api/v2/alerts/groups")
    async def alert_groups() -> JSONResponse:
        return JSONResponse(apis.grafana_alert_groups(clock()))

    @app.get("/grafana/api/prometheus/grafana/api/v1/rules")
    async def alert_rules() -> dict[str, Any]:
        return apis.grafana_rules(clock())

    @app.get("/grafana/api/search")
    async def search(query: str = "") -> JSONResponse:
        return JSONResponse(apis.search_dashboards(query))

    @app.get("/grafana/api/dashboards/uid/{uid}")
    async def dashboard(uid: str) -> dict[str, Any]:
        found = apis.dashboard(uid)
        if found is None:
            raise HTTPException(404, "Dashboard not found")
        return found

    # --- Prometheus and Loki, read-only and within limits ---

    async def _forward(request: Request, upstream: str, path: str) -> Response:
        if not upstream:
            raise HTTPException(503, "upstream not configured")
        items = request.query_params.multi_items()
        try:
            check_query(single_values(items), clock())
        except QueryRefusedError as refused:
            return JSONResponse({"status": "error", "errorType": "bad_data", "error": str(refused)}, status_code=400)
        client: httpx.AsyncClient = request.app.state.upstream
        params: list[tuple[str, str | int | float | bool | None]] = list(items)
        try:
            async with client.stream("GET", f"{upstream}/{path}", params=params) as reply:
                body = bytearray()
                async for chunk in reply.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_REPLY_BYTES:
                        logger.warning("Demo upstream reply over %d bytes for %s", MAX_REPLY_BYTES, path)
                        raise HTTPException(502, "the reply was too large: narrow the query")
                headers = {k: v for k, v in reply.headers.items() if k.lower() in _FORWARD_HEADERS}
                return Response(bytes(body), status_code=reply.status_code, headers=headers)
        except httpx.TimeoutException:
            raise HTTPException(504, "the query took too long: narrow it") from None
        except httpx.HTTPError as exc:
            logger.warning("Demo upstream %s failed: %s", upstream, exc)
            raise HTTPException(502, "upstream unavailable") from None

    @app.get("/prometheus/{path:path}")
    async def prometheus(path: str, request: Request) -> Response:
        if not _allowed(path, PROMETHEUS_PATHS):
            raise HTTPException(404)
        return await _forward(request, prometheus_upstream, path)

    @app.get("/loki/{path:path}")
    async def loki(path: str, request: Request) -> Response:
        if not _allowed(path, LOKI_PATHS):
            raise HTTPException(404)
        return await _forward(request, loki_upstream, path)

    return app


def create_scrape_app(clock: Clock = time.time) -> FastAPI:
    """The app the demo Prometheus scrapes: made-up metrics and the first-start backfill. Not for the agent."""
    app = FastAPI(title="sre-agent demo fixture scrape", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/metrics/{job}")
    async def metrics(job: str, host: str = "") -> PlainTextResponse:
        now = clock()
        try:
            if job in exporter.HOST_JOBS:
                text = exporter.HOST_JOBS[job](host, now).text()
            elif job in exporter.JOBS:
                text = exporter.JOBS[job](now).text()
            else:
                raise KeyError(job)
        except exporter.ExporterDownError:
            return PlainTextResponse("exporter unavailable\n", status_code=503)
        except KeyError:
            raise HTTPException(404) from None
        return PlainTextResponse(text, media_type="text/plain; version=0.0.4")

    @app.get("/backfill")
    async def backfill() -> StreamingResponse:
        """History for a fresh demo Prometheus, in OpenMetrics (targets.backfill)."""

        def chunks() -> Iterator[str]:
            batch: list[str] = []
            for line in targets.backfill(clock()):
                batch.append(line)
                if len(batch) >= 5000:
                    yield "\n".join(batch) + "\n"
                    batch = []
            yield "\n".join(batch) + "\n"

        return StreamingResponse(chunks(), media_type="application/openmetrics-text; version=1.0.0")

    return app
