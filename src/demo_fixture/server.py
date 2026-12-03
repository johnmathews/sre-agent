"""The fixture server: the one host the public demo may reach (docs/demo.md, "The fixture homelab").

- ``/proxmox/api2/json/...``, ``/pbs/api2/json/...`` and ``/grafana/api/...`` answer from ``apis``.
- ``/prometheus/api/v1/...`` and ``/loki/loki/api/v1/...`` pass GET requests to the demo Prometheus and Loki,
  so the demo agent sees one host. Nothing else is forwarded: no writes, no admin paths.
- ``/metrics/<job>`` is what the demo Prometheus scrapes (``exporter``), and ``/backfill`` the history it loads
  on its first start (``targets.backfill``).

It holds no secret and reaches nothing but the demo Prometheus and Loki given to ``create_app``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

from src.demo_fixture import apis, exporter, logs, targets
from src.demo_fixture import scenario as s

logger = logging.getLogger(__name__)

Clock = Callable[[], float]

# Read-only API paths forwarded upstream; anything else under the prefix is 404.
PROMETHEUS_PATHS = (
    "api/v1/query",
    "api/v1/query_range",
    "api/v1/series",
    "api/v1/labels",
    "api/v1/label/",
    "api/v1/metadata",
    "api/v1/targets",
    "api/v1/status/buildinfo",
)
LOKI_PATHS = (
    "loki/api/v1/query",
    "loki/api/v1/query_range",
    "loki/api/v1/labels",
    "loki/api/v1/label/",
    "loki/api/v1/series",
)
_FORWARD_HEADERS = ("content-type",)


def _allowed(path: str, allowed: tuple[str, ...]) -> bool:
    """``path`` is one of ``allowed``, or under one ending in ``/``; never a path that climbs out with ``..``."""
    if ".." in path.split("/"):
        return False
    return any(path == prefix or (prefix.endswith("/") and path.startswith(prefix)) for prefix in allowed)


def create_app(
    prometheus_upstream: str = "",
    loki_upstream: str = "",
    clock: Clock = time.time,
    push_logs: bool = False,
    upstream_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """The fixture app. ``push_logs`` starts the Loki log pusher (``logs.run_pusher``) with the app."""

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        pusher: asyncio.Task[None] | None = None
        if push_logs and loki_upstream:
            pusher = asyncio.create_task(logs.run_pusher(loki_upstream))
        async with httpx.AsyncClient(timeout=60, transport=upstream_transport) as client:
            app.state.upstream = client
            yield
        if pusher is not None:
            pusher.cancel()

    app = FastAPI(title="sre-agent demo fixture", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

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

    # --- scrape targets ---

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

    # --- Prometheus and Loki, read-only ---

    async def _forward(request: Request, upstream: str, path: str) -> Response:
        if not upstream:
            raise HTTPException(503, "upstream not configured")
        client: httpx.AsyncClient = request.app.state.upstream
        try:
            reply = await client.get(f"{upstream}/{path}", params=list(request.query_params.multi_items()))
        except httpx.HTTPError as exc:
            logger.warning("Demo upstream %s failed: %s", upstream, exc)
            raise HTTPException(502, "upstream unavailable") from None
        headers = {k: v for k, v in reply.headers.items() if k.lower() in _FORWARD_HEADERS}
        return Response(reply.content, status_code=reply.status_code, headers=headers)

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
