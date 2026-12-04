"""FastAPI backend for the SRE assistant.

Provides HTTP endpoints so the agent can be consumed by web clients.
The agent is built once at startup and shared across requests.
"""

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, field_validator
from starlette.middleware import Middleware
from starlette.responses import JSONResponse, StreamingResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from src.agent.agent import build_agent, invoke_agent, stream_agent
from src.agent.demo import DEMO_FAILURE_MESSAGE, build_demo_agent, install_egress_guard
from src.agent.history import (
    ConversationMetadata,
    _validate_session_id_path_safe,
    delete_conversation,
    get_conversation,
    list_conversations,
    migrate_history_files,
    owned_by,
    owner_conflict,
    prune_conversations,
    rename_conversation,
    search_conversations,
)
from src.agent.retrieval.index import index_state, keep_index_current
from src.agent.tool_registry import enabled_count
from src.api.auth import AuthErrorReason, CurrentAccount, CurrentVisitor, open_auth
from src.api.auth import router as auth_router
from src.api.demo import DemoVisitor, client_address, take_question
from src.api.incidents import log_incident_explainer_status, missing_incident_settings, start_incident_recovery
from src.api.incidents import router as incidents_router
from src.api.mcp_access import McpAccessCheck, mcp_access_config
from src.api.upgrades import router as upgrades_router
from src.api.upgrades import warn_if_approval_unconfigured
from src.auth.store import Account
from src.config import demo_context, get_settings
from src.memory.store import log_memory_status
from src.observability.logs import configure_app_logging
from src.observability.metrics import (
    APP_INFO,
    COMPONENT_HEALTHY,
    REPORT_DURATION,
    REPORTS_TOTAL,
    REQUEST_DURATION,
    REQUESTS_IN_PROGRESS,
    REQUESTS_TOTAL,
    observe_runbook_index,
)
from src.report.email import is_email_configured, send_report_email
from src.report.generator import generate_report
from src.report.scheduler import start_scheduler, stop_scheduler
from src.upgrades.deploy import start_startup_verification, wait_for_deploys

if TYPE_CHECKING:
    from fastmcp import FastMCP

logger = logging.getLogger(__name__)

# Must stay well under Docker's default 10 s stop timeout (the compose service sets no stop_grace_period and uvicorn
# is PID 1): after that SIGKILL lands, and interrupted deploys could no longer record themselves.
SHUTDOWN_DEPLOY_WAIT_SECONDS = 5.0


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------


class AskRequest(BaseModel):
    """Request body for POST /ask."""

    question: str
    session_id: str | None = None
    # IANA timezone name from the user's device (e.g. the browser's
    # ``Intl.DateTimeFormat().resolvedOptions().timeZone``). Optional —
    # falls back to ``settings.user_timezone`` when omitted, which is what
    # CLI clients, scheduled reports, and direct MCP callers do.
    user_timezone: str | None = None

    @field_validator("session_id")
    @classmethod
    def _validate_session_id(cls, value: str | None) -> str | None:
        """Reject unsafe IDs (glob wildcards, paths) with the history layer's own rule."""
        if value is None or value == "":
            return None
        if not _validate_session_id_path_safe(value):
            raise ValueError("session_id must be 1-64 characters from A-Z, a-z, 0-9, '_' and '-'")
        return value

    @field_validator("user_timezone")
    @classmethod
    def _validate_user_timezone(cls, value: str | None) -> str | None:
        """Reject non-IANA values at the request boundary so clients fail fast."""
        if value is None or value == "":
            return None
        from src.agent.tools.clock import is_valid_timezone

        if not is_valid_timezone(value):
            raise ValueError(
                f"user_timezone={value!r} is not a valid IANA timezone. "
                "Use a continent/city name like 'Europe/Amsterdam' or 'Asia/Seoul', "
                "not an abbreviation like 'CEST' or a fixed offset."
            )
        return value


class AskResponse(BaseModel):
    """Response body for POST /ask."""

    response: str
    session_id: str


class ReportRequest(BaseModel):
    """Request body for POST /report."""

    lookback_days: int | None = None


class ReportResponse(BaseModel):
    """Response body for POST /report."""

    report: str
    emailed: bool
    timestamp: str


class ComponentHealth(BaseModel):
    """Health status of a single infrastructure component."""

    name: str
    status: str
    detail: str | None = None


class HealthResponse(BaseModel):
    """Response body for GET /health."""

    status: str
    model: str
    components: list[ComponentHealth]


class ConversationSummary(BaseModel):
    """Metadata summary of a stored conversation."""

    session_id: str
    title: str
    created_at: str
    updated_at: str
    turn_count: int
    model: str
    provider: str


class ConversationDetail(BaseModel):
    """Full conversation payload including all turns."""

    session_id: str
    title: str
    created_at: str
    updated_at: str
    turn_count: int
    model: str
    provider: str
    turns: list[dict[str, str]]


class RenameRequest(BaseModel):
    """Request body for PATCH /conversations/{id}."""

    title: str


class SearchMatch(BaseModel):
    """A single matching snippet within a conversation."""

    role: str
    snippet: str


class ConversationSearchResult(BaseModel):
    """A conversation that matched a search query."""

    session_id: str
    title: str
    created_at: str
    updated_at: str
    turn_count: int
    model: str
    provider: str
    matches: list[SearchMatch]


# ---------------------------------------------------------------------------
# Application lifespan
# ---------------------------------------------------------------------------

_RETENTION_INTERVAL_S = 86400.0


async def _apply_retention(history_dir: str, days: int) -> None:
    """Delete conversations last updated more than ``days`` ago, off the event loop, and log how many."""
    removed = await asyncio.to_thread(prune_conversations, history_dir, days, datetime.now(UTC))
    logger.info("Conversation retention (%d days): deleted %d file(s)", days, removed)


async def _keep_retention(history_dir: str, days: int) -> None:
    """Apply retention once a day until cancelled."""
    while True:
        await asyncio.sleep(_RETENTION_INTERVAL_S)
        await _apply_retention(history_dir, days)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Build the agent once at startup, tear down on shutdown."""
    settings = get_settings()
    configure_app_logging(settings.log_level)
    active_model = settings.anthropic_model if settings.llm_provider == "anthropic" else settings.openai_model
    APP_INFO.info({"version": "0.1.0", "model": active_model})

    logger.info("Building SRE assistant agent...")
    try:
        agent = build_agent()
        app.state.agent = agent
        logger.info("Agent ready")
    except Exception:
        logger.exception("Failed to build agent at startup")
        raise

    # Migrate legacy history files to the unified format (idempotent)
    retention_check: asyncio.Task[None] | None = None
    if settings.conversation_history_dir:
        _ = migrate_history_files(settings.conversation_history_dir)
        # CONVERSATION_RETENTION_DAYS: now and then daily. 0 (the default) keeps every conversation.
        if settings.conversation_retention_days > 0:
            await _apply_retention(settings.conversation_history_dir, settings.conversation_retention_days)
            retention_check = asyncio.create_task(
                _keep_retention(settings.conversation_history_dir, settings.conversation_retention_days)
            )

    async with AsyncExitStack() as stack:
        # Mount the MCP server. McpAccessCheck runs inside it, ahead of the transport: it checks the Cloudflare Access
        # JWT in the mode MCP_ACCESS_MODE sets (read once here) and names the client for the tool metrics.
        from src.api.mcp_server import build_fastmcp_server

        mcp_server = build_fastmcp_server(settings)
        access_check = Middleware(McpAccessCheck, config=mcp_access_config())
        mcp_app = mcp_server.http_app(path="/", stateless_http=True, middleware=[access_check])
        await stack.enter_async_context(mcp_app.router.lifespan_context(mcp_app))
        app.state.mcp_server = mcp_server
        app.state.mcp_app = mcp_app
        # /health compares list_tools() with this count: the registry's mcp specs these settings enable.
        app.state.mcp_expected_tools = enabled_count(settings, "mcp")
        tool_count = len(await mcp_server.list_tools())
        logger.info("MCP server mounted at /mcp (%d tools)", tool_count)

        credentials_check: asyncio.Task[None] | None = None
        if settings.llm_provider == "anthropic":
            from src.agent.oauth_refresh import credentials_healthy, keep_fresh
            from src.observability.metrics import observe_claude_credentials

            observe_claude_credentials(credentials_healthy)
            if settings.claude_credentials_check_interval_s > 0:
                credentials_check = asyncio.create_task(keep_fresh(settings.claude_credentials_check_interval_s))

        # The runbook index: checked now and every interval in the background, rebuilt when out of date, exported as
        # the sre_assistant_runbook_index_* gauges. /health and /mcp serve while a rebuild runs.
        observe_runbook_index(index_state)
        index_check = asyncio.create_task(
            keep_index_current(settings.runbook_index_check_interval_s, settings.runbook_index_auto_rebuild)
        )

        # Accounts and login (docs/auth.md). None = not configured: the protected routes answer 503.
        app.state.auth = open_auth(settings)
        if app.state.auth is not None:
            stack.callback(app.state.auth.conn.close)
        app.state.api_docs_enabled = settings.api_docs_enabled

        # The public demo (docs/demo.md): anonymous, made-up data only. The guard is on whether or not the demo is.
        install_egress_guard()
        app.state.demo_enabled = settings.demo_enabled
        app.state.demo_agent = build_demo_agent(settings)
        if settings.api_docs_enabled:
            logger.warning("API docs enabled at /docs, /redoc and /openapi.json (API_DOCS_ENABLED)")

        start_scheduler()
        warn_if_approval_unconfigured()
        log_incident_explainer_status()
        log_memory_status()
        if not missing_incident_settings():
            # Background task: finishes incidents a restart left behind without delaying startup.
            start_incident_recovery()
        start_startup_verification()
        yield
        # Stop routing to the MCP app before its lifespan (the exit stack) closes.
        app.state.mcp_app = None
        app.state.mcp_server = None
        app.state.mcp_expected_tools = 0
        stop_scheduler()
        # Let in-flight upgrade deploys finish (bounded); any still running are recorded as interrupted.
        await wait_for_deploys(SHUTDOWN_DEPLOY_WAIT_SECONDS)
        if credentials_check is not None:
            credentials_check.cancel()
        index_check.cancel()
        if retention_check is not None:
            retention_check.cancel()
        logger.info("Shutting down SRE assistant")


# FastAPI's docs routes are defined below and answer 404 unless API_DOCS_ENABLED (settings load lazily).
app = FastAPI(title="HomeLab SRE Assistant", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def _docs_enabled() -> None:
    """The docs routes answer 404 unless API_DOCS_ENABLED (read at startup)."""
    if not getattr(app.state, "api_docs_enabled", False):
        raise HTTPException(status_code=404, detail="Not Found")


@app.get("/openapi.json", include_in_schema=False, dependencies=[Depends(_docs_enabled)])
async def openapi_json() -> JSONResponse:
    return JSONResponse(app.openapi())


@app.get("/docs", include_in_schema=False, dependencies=[Depends(_docs_enabled)])
async def swagger_docs() -> Response:
    return get_swagger_ui_html(openapi_url="/openapi.json", title=app.title)


@app.get("/redoc", include_in_schema=False, dependencies=[Depends(_docs_enabled)])
async def redoc_docs() -> Response:
    return get_redoc_html(openapi_url="/openapi.json", title=app.title)


# ---------------------------------------------------------------------------
# Middleware: rewrite /mcp → /mcp/ so Starlette mount() works without a 307
# redirect (some MCP clients, including Claude Code, don't follow redirects).
# ---------------------------------------------------------------------------


class TrailingSlashForMCP:
    """Add trailing slash to ``/mcp`` requests so the mounted sub-app handles them."""

    def __init__(self, inner: ASGIApp) -> None:
        self._inner = inner

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] == "/mcp":
            scope = dict(scope, path="/mcp/", raw_path=b"/mcp/")
        await self._inner(scope, receive, send)


class MCPDispatch:
    """Forward ``/mcp`` to the FastMCP app held in ``app.state.mcp_app``.

    Mounted once at import. The lifespan sets and clears ``app.state.mcp_app``, so a second lifespan (a restart
    in tests) serves a fresh MCP app instead of a stale one. Outside the lifespan the answer is 503.
    """

    def __init__(self, fastapi_app: FastAPI) -> None:
        self._app = fastapi_app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        mcp_app: ASGIApp | None = getattr(self._app.state, "mcp_app", None)
        if mcp_app is None:
            if scope["type"] == "http":
                response = JSONResponse({"error": "MCP server not started"}, status_code=503)
                await response(scope, receive, send)
            return
        await mcp_app(scope, receive, send)


app.mount("/mcp", MCPDispatch(app))
app.add_middleware(TrailingSlashForMCP)
# Upgrade Advisor approval page and guarded deploy (404 unless the advisor is configured).
app.include_router(upgrades_router)
# Gatus incident webhook (503 unless INCIDENT_WEBHOOK_TOKEN and INCIDENT_DB_PATH are set).
app.include_router(incidents_router)
# Login: /auth/login, /auth/logout, /auth/me (src/api/auth.py).
app.include_router(auth_router)


# ---------------------------------------------------------------------------
# SSE heartbeat wrapper
# ---------------------------------------------------------------------------

type SSEEvent = dict[str, str]

# Interval between heartbeat SSE events (seconds).  Must be shorter than
# Cloudflare's 100 s idle timeout and typical client/proxy read timeouts.
_HEARTBEAT_INTERVAL_SECONDS = 15.0


async def _with_heartbeats(
    events: AsyncIterator[SSEEvent],
    interval: float = _HEARTBEAT_INTERVAL_SECONDS,
) -> AsyncIterator[SSEEvent]:
    """Wrap an async event stream with periodic heartbeat events.

    During long tool executions the agent may not yield any events for 30-60+
    seconds.  Without heartbeats the Cloudflare tunnel (100 s idle) or HTTP
    proxies in front of the client will close the connection.

    Heartbeat events have ``{"type": "heartbeat", "content": ""}``.  Clients
    that don't recognize this type should silently ignore them.
    """
    queue: asyncio.Queue[SSEEvent | None] = asyncio.Queue()
    source_error: BaseException | None = None

    async def _producer() -> None:
        nonlocal source_error
        try:
            async for event in events:
                await queue.put(event)
        except BaseException as exc:
            source_error = exc
        finally:
            await queue.put(None)  # sentinel

    async def _heartbeat() -> None:
        while True:
            await asyncio.sleep(interval)
            await queue.put({"type": "heartbeat", "content": ""})

    producer = asyncio.create_task(_producer())
    heartbeat = asyncio.create_task(_heartbeat())

    try:
        while True:
            item = await queue.get()
            if item is None:
                break
            yield item
    finally:
        heartbeat.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat
        if not producer.done():
            await producer

    if source_error is not None:
        raise source_error


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@app.get("/metrics")
async def metrics() -> Response:
    """Expose Prometheus metrics in exposition format.

    Rendered in a thread: the runbook index gauges read the store and the runbook files, which must not block /mcp.
    """
    return Response(content=await asyncio.to_thread(generate_latest), media_type=CONTENT_TYPE_LATEST)


def _refuse_another_accounts_session(session_id: str | None, account: Account) -> None:
    """404 when ``session_id`` names a conversation the account does not own (another's, or one not yet claimed)."""
    history_dir = get_settings().conversation_history_dir
    if session_id and history_dir and owner_conflict(history_dir, session_id, account.username):
        logger.warning("Refused session_id %s: not a conversation of account %s", session_id, account.username)
        raise HTTPException(status_code=404, detail="Conversation not found")


def _demo_agent_for(http_request: Request) -> Any:
    """The demo agent, once this question is counted: 503 without one (never production's), 429 past a cap.

    Checked before any model call, so a spent cap costs nothing.
    """
    agent = getattr(app.state, "demo_agent", None)
    if agent is None:
        raise HTTPException(
            status_code=503,
            detail={"reason": AuthErrorReason.DEMO_UNAVAILABLE, "message": "The demo is not available right now"},
        )
    settings = get_settings()
    if not take_question(
        app.state.auth.conn,
        client_address(http_request),
        now=datetime.now(UTC),
        per_address=settings.demo_daily_per_address,
        total=settings.demo_daily_total,
    ):
        raise HTTPException(
            status_code=429,
            detail={"reason": AuthErrorReason.DEMO_CAP, "message": "The demo has answered all it can today"},
        )
    return agent


def _route_question(
    request: AskRequest, visitor: Account | DemoVisitor, http_request: Request
) -> tuple[Any, str, contextlib.AbstractContextManager[None]]:
    """(agent, session_id, context to run it in) for the visitor.

    A demo visitor gets the demo agent in ``demo_context`` and a fresh session id: the demo keeps no history.
    """
    if isinstance(visitor, DemoVisitor):
        return _demo_agent_for(http_request), uuid4().hex[:8], demo_context()
    _refuse_another_accounts_session(request.session_id, visitor)
    return app.state.agent, request.session_id or uuid4().hex[:8], owned_by(visitor.username)


@app.post("/ask", response_model=AskResponse)
async def ask(request: AskRequest, visitor: CurrentVisitor, http_request: Request) -> AskResponse:
    """Send a question to the SRE assistant and get a response."""
    agent, session_id, acting_as = _route_question(request, visitor, http_request)
    settings = get_settings()
    REQUESTS_IN_PROGRESS.labels(endpoint="/ask").inc()
    start = time.monotonic()

    from src.agent.tools.clock import request_user_timezone

    try:
        with request_user_timezone(request.user_timezone), acting_as:
            coro = invoke_agent(
                agent,
                request.question,
                session_id=session_id,
            )
            timeout = settings.request_timeout_seconds
            if timeout > 0:
                response = await asyncio.wait_for(coro, timeout=timeout)
            else:
                response = await coro
    except TimeoutError:
        duration = time.monotonic() - start
        REQUESTS_TOTAL.labels(endpoint="/ask", status="error").inc()
        REQUEST_DURATION.labels(endpoint="/ask").observe(duration)
        logger.warning("Request timed out after %.1fs", duration)
        raise HTTPException(
            status_code=504,
            detail=f"Request timed out after {duration:.0f}s",
        ) from None
    except Exception as exc:
        REQUESTS_TOTAL.labels(endpoint="/ask", status="error").inc()
        REQUEST_DURATION.labels(endpoint="/ask").observe(time.monotonic() - start)
        logger.exception("Agent invocation failed")
        detail = DEMO_FAILURE_MESSAGE if isinstance(visitor, DemoVisitor) else str(exc)
        raise HTTPException(status_code=500, detail=detail) from exc
    finally:
        REQUESTS_IN_PROGRESS.labels(endpoint="/ask").dec()

    duration = time.monotonic() - start
    REQUEST_DURATION.labels(endpoint="/ask").observe(duration)
    REQUESTS_TOTAL.labels(endpoint="/ask", status="success").inc()

    return AskResponse(response=response, session_id=session_id)


@app.post("/ask/stream")
async def ask_stream(request: AskRequest, visitor: CurrentVisitor, http_request: Request) -> StreamingResponse:
    """Stream agent progress as Server-Sent Events.

    Events are JSON objects with ``type`` (status/tool_start/tool_end/answer/error)
    and ``content`` fields, sent in SSE ``data:`` format.
    """
    agent, session_id, acting_as = _route_question(request, visitor, http_request)
    REQUESTS_IN_PROGRESS.labels(endpoint="/ask").inc()
    start = time.monotonic()

    from src.agent.tools.clock import request_user_timezone

    async def event_generator() -> AsyncIterator[str]:
        try:
            with request_user_timezone(request.user_timezone), acting_as:
                raw_events = stream_agent(
                    agent,
                    request.question,
                    session_id=session_id,
                )
                async for event in _with_heartbeats(raw_events):
                    yield f"data: {json.dumps(event)}\n\n"

                    if event.get("type") == "answer":
                        REQUESTS_TOTAL.labels(endpoint="/ask", status="success").inc()
                    elif event.get("type") == "error":
                        REQUESTS_TOTAL.labels(endpoint="/ask", status="error").inc()
        except Exception as exc:
            logger.exception("Streaming agent invocation failed")
            content = DEMO_FAILURE_MESSAGE if isinstance(visitor, DemoVisitor) else str(exc)
            yield f"data: {json.dumps({'type': 'error', 'content': content})}\n\n"
            REQUESTS_TOTAL.labels(endpoint="/ask", status="error").inc()
        finally:
            duration = time.monotonic() - start
            REQUEST_DURATION.labels(endpoint="/ask").observe(duration)
            REQUESTS_IN_PROGRESS.labels(endpoint="/ask").dec()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


async def _mcp_server_health() -> ComponentHealth:
    """``mcp_server`` is healthy only when the server and the dispatch target are set and it lists every tool the
    lifespan registered, a count above zero."""
    mcp_server: FastMCP | None = getattr(app.state, "mcp_server", None)
    if mcp_server is None or getattr(app.state, "mcp_app", None) is None:
        return ComponentHealth(name="mcp_server", status="unhealthy", detail="MCP server not started")
    expected: int = getattr(app.state, "mcp_expected_tools", 0)
    try:
        listed = len(await mcp_server.list_tools())
    except Exception as exc:
        logger.warning("/health: MCP list_tools failed", exc_info=True)
        return ComponentHealth(name="mcp_server", status="unhealthy", detail=f"list_tools failed: {type(exc).__name__}")
    if expected <= 0:
        return ComponentHealth(name="mcp_server", status="unhealthy", detail="no MCP tools registered")
    if listed != expected:
        return ComponentHealth(
            name="mcp_server", status="unhealthy", detail=f"{listed} tools listed, {expected} registered"
        )
    return ComponentHealth(name="mcp_server", status="healthy")


@app.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    """Check health of the assistant and its dependencies."""
    settings = get_settings()
    components: list[ComponentHealth] = []

    # --- Prometheus ---
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{settings.prometheus_url}/-/healthy")
            if resp.status_code == 200:
                components.append(ComponentHealth(name="prometheus", status="healthy"))
            else:
                components.append(
                    ComponentHealth(
                        name="prometheus",
                        status="unhealthy",
                        detail=f"HTTP {resp.status_code}",
                    )
                )
    except Exception as exc:
        components.append(ComponentHealth(name="prometheus", status="unhealthy", detail=str(exc)))

    # --- Grafana ---
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                f"{settings.grafana_url}/api/health",
                headers={"Authorization": f"Bearer {settings.grafana_service_account_token}"},
            )
            if resp.status_code == 200:
                components.append(ComponentHealth(name="grafana", status="healthy"))
            else:
                components.append(
                    ComponentHealth(
                        name="grafana",
                        status="unhealthy",
                        detail=f"HTTP {resp.status_code}",
                    )
                )
    except Exception as exc:
        components.append(ComponentHealth(name="grafana", status="unhealthy", detail=str(exc)))

    # --- Loki (optional) ---
    if settings.loki_url:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(f"{settings.loki_url}/ready")
                if resp.status_code == 200:
                    components.append(ComponentHealth(name="loki", status="healthy"))
                else:
                    components.append(
                        ComponentHealth(
                            name="loki",
                            status="unhealthy",
                            detail=f"HTTP {resp.status_code}",
                        )
                    )
        except Exception as exc:
            components.append(ComponentHealth(name="loki", status="unhealthy", detail=str(exc)))

    # --- TrueNAS SCALE (optional) ---
    if settings.truenas_url and not settings.truenas_url.lower().startswith("https://"):
        # Never send the API key in clear; the tools refuse it the same way.
        components.append(
            ComponentHealth(name="truenas", status="unhealthy", detail="TRUENAS_URL must be https; key not sent")
        )
    elif settings.truenas_url:
        try:
            verify: bool = settings.truenas_verify_ssl
            async with httpx.AsyncClient(timeout=5.0, verify=verify) as client:
                resp = await client.get(
                    f"{settings.truenas_url}/api/v2.0/core/ping",
                    headers={"Authorization": f"Bearer {settings.truenas_api_key}"},
                )
                if resp.status_code == 200:
                    components.append(ComponentHealth(name="truenas", status="healthy"))
                else:
                    components.append(
                        ComponentHealth(
                            name="truenas",
                            status="unhealthy",
                            detail=f"HTTP {resp.status_code}",
                        )
                    )
        except Exception as exc:
            components.append(ComponentHealth(name="truenas", status="unhealthy", detail=str(exc)))

    # --- Proxmox VE (optional) ---
    if settings.proxmox_url:
        try:
            async with httpx.AsyncClient(timeout=5.0, verify=False) as client:
                resp = await client.get(
                    f"{settings.proxmox_url}/api2/json/version",
                    headers={"Authorization": f"PVEAPIToken={settings.proxmox_api_token}"},
                )
                if resp.status_code == 200:
                    components.append(ComponentHealth(name="proxmox", status="healthy"))
                else:
                    components.append(
                        ComponentHealth(
                            name="proxmox",
                            status="unhealthy",
                            detail=f"HTTP {resp.status_code}",
                        )
                    )
        except Exception as exc:
            components.append(ComponentHealth(name="proxmox", status="unhealthy", detail=str(exc)))

    # --- Proxmox Backup Server (optional) ---
    if settings.pbs_url:
        try:
            async with httpx.AsyncClient(timeout=5.0, verify=False) as client:
                resp = await client.get(
                    f"{settings.pbs_url}/api2/json/version",
                    headers={"Authorization": f"PBSAPIToken={settings.pbs_api_token}"},
                )
                if resp.status_code == 200:
                    components.append(ComponentHealth(name="pbs", status="healthy"))
                else:
                    components.append(
                        ComponentHealth(
                            name="pbs",
                            status="unhealthy",
                            detail=f"HTTP {resp.status_code}",
                        )
                    )
        except Exception as exc:
            components.append(ComponentHealth(name="pbs", status="unhealthy", detail=str(exc)))

    # --- OAuth token (SDK path only) ---
    if settings.llm_provider == "anthropic":
        try:
            from src.agent.oauth_refresh import get_token_health

            token_status, token_detail = get_token_health()
            components.append(ComponentHealth(name="oauth_token", status=token_status, detail=token_detail))
        except Exception as exc:
            components.append(ComponentHealth(name="oauth_token", status="unhealthy", detail=str(exc)))

    # --- Vector store (the runbook index) ---
    # Unhealthy when a search would find nothing. Out of date is healthy with a detail: the server rebuilds it, and
    # Grafana's "runbook index out of date" rule pages when that keeps failing.
    index = await asyncio.to_thread(index_state)
    if index.chunks > 0 and index.error is None:
        components.append(
            ComponentHealth(name="vector_store", status="healthy", detail=None if index.in_sync else index.describe())
        )
    else:
        components.append(
            ComponentHealth(
                name="vector_store",
                status="unhealthy",
                detail=f"{index.describe()}; see runbooks/rebuilding-the-vector-store.md",
            )
        )

    # --- MCP server ---
    components.append(await _mcp_server_health())

    # --- Update Prometheus gauges ---
    for comp in components:
        COMPONENT_HEALTHY.labels(component=comp.name).set(1.0 if comp.status == "healthy" else 0.0)

    # --- Overall status ---
    healthy_count = sum(1 for c in components if c.status == "healthy")
    if healthy_count == len(components):
        overall = "healthy"
    elif healthy_count == 0:
        overall = "unhealthy"
    else:
        overall = "degraded"

    active_model = settings.anthropic_model if settings.llm_provider == "anthropic" else settings.openai_model
    return HealthResponse(status=overall, model=active_model, components=components)


# ---------------------------------------------------------------------------
# Conversation management endpoints
# ---------------------------------------------------------------------------


_SESSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _validate_session_id(session_id: str) -> None:
    """Reject session_ids that could enable path traversal or weird paths."""
    if not _SESSION_ID_PATTERN.fullmatch(session_id):
        raise HTTPException(status_code=400, detail="Invalid session_id")


def _require_history_dir() -> str:
    """Return the history directory, or raise 503 if persistence is disabled."""
    settings = get_settings()
    if not settings.conversation_history_dir:
        raise HTTPException(status_code=503, detail="Conversation history is disabled")
    return settings.conversation_history_dir


@app.get("/conversations", response_model=list[ConversationSummary])
async def list_conversations_endpoint(account: CurrentAccount) -> list[ConversationSummary]:
    """List the account's conversations, most-recently-updated first."""
    history_dir = _require_history_dir()
    # Reads every history file: off the event loop (#41).
    items: list[ConversationMetadata] = await asyncio.to_thread(list_conversations, history_dir, owner=account.username)
    return [ConversationSummary(**item) for item in items]


@app.get("/conversations/search", response_model=list[ConversationSearchResult])
async def search_conversations_endpoint(
    account: CurrentAccount,
    q: str = "",
    limit: int = 20,
) -> list[ConversationSearchResult]:
    """Full-text search across the account's conversation titles and turn content."""
    if not q.strip():
        return []
    history_dir = _require_history_dir()
    results = await asyncio.to_thread(
        search_conversations, history_dir, q, max_results=min(limit, 50), owner=account.username
    )
    return [
        ConversationSearchResult(
            session_id=r["session_id"],
            title=r["title"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
            turn_count=r["turn_count"],
            model=r["model"],
            provider=r["provider"],
            matches=[SearchMatch(**m) for m in r["matches"]],
        )
        for r in results
    ]


@app.get("/conversations/{session_id}", response_model=ConversationDetail)
async def get_conversation_endpoint(session_id: str, account: CurrentAccount) -> ConversationDetail:
    """Fetch one of the account's conversations by session_id (404 for anyone else's)."""
    _validate_session_id(session_id)
    history_dir = _require_history_dir()
    data = get_conversation(history_dir, session_id, owner=account.username)
    if data is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return ConversationDetail(**data)


@app.delete("/conversations/{session_id}", status_code=204)
async def delete_conversation_endpoint(session_id: str, account: CurrentAccount) -> Response:
    """Delete one of the account's conversations by session_id (404 for anyone else's)."""
    _validate_session_id(session_id)
    history_dir = _require_history_dir()
    removed = delete_conversation(history_dir, session_id, owner=account.username)
    if not removed:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return Response(status_code=204)


@app.patch("/conversations/{session_id}", response_model=ConversationDetail)
async def rename_conversation_endpoint(
    session_id: str,
    request: RenameRequest,
    account: CurrentAccount,
) -> ConversationDetail:
    """Update the title of one of the account's conversations (404 for anyone else's)."""
    _validate_session_id(session_id)
    if not request.title.strip():
        raise HTTPException(status_code=422, detail="Title must not be empty")
    history_dir = _require_history_dir()
    updated = rename_conversation(history_dir, session_id, request.title, owner=account.username)
    if not updated:
        raise HTTPException(status_code=404, detail="Conversation not found")
    data = get_conversation(history_dir, session_id, owner=account.username)
    if data is None:  # pragma: no cover - raced deletion
        raise HTTPException(status_code=404, detail="Conversation not found")
    return ConversationDetail(**data)


@app.post("/report", response_model=ReportResponse)
async def report(account: CurrentAccount, request: ReportRequest | None = None) -> ReportResponse:  # noqa: ARG001
    """Generate a reliability report on demand."""
    lookback_days = request.lookback_days if request else None
    start = time.monotonic()

    try:
        result = await generate_report(lookback_days)
        emailed = False
        if is_email_configured():
            emailed = await asyncio.to_thread(send_report_email, result.markdown, result.html)

        duration = time.monotonic() - start
        REPORTS_TOTAL.labels(trigger="manual", status="success").inc()
        REPORT_DURATION.observe(duration)
        REQUESTS_TOTAL.labels(endpoint="/report", status="success").inc()
        REQUEST_DURATION.labels(endpoint="/report").observe(duration)

        return ReportResponse(
            report=result.markdown,
            emailed=emailed,
            timestamp=datetime.now(UTC).isoformat(),
        )
    except Exception as exc:
        duration = time.monotonic() - start
        REPORTS_TOTAL.labels(trigger="manual", status="error").inc()
        REPORT_DURATION.observe(duration)
        REQUESTS_TOTAL.labels(endpoint="/report", status="error").inc()
        REQUEST_DURATION.labels(endpoint="/report").observe(duration)
        logger.exception("Report generation failed")
        raise HTTPException(status_code=500, detail=str(exc)) from exc
