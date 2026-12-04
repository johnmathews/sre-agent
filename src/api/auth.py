"""Login routes and the session dependency for the web UI's routes (`docs/auth.md`).

- ``POST /auth/login``, ``POST /auth/logout``, ``GET /auth/me``, ``POST /auth/demo`` (start the public demo,
  docs/demo.md) and ``GET /auth/demo`` (whether it is on, and its daily limit).
- ``require_account``: the dependency on ``/conversations*`` and ``/report``. It answers 503 when login is not
  configured (no ``AUTH_DB_PATH``: fail closed), 401 without a live session, 403 ``demo`` to a demo visitor, and
  403 when a write (any method but GET/HEAD) carries an ``Origin`` outside ``AUTH_PUBLIC_ORIGINS``. SameSite=Lax
  alone would let sibling hosts of the same site send writes.
- ``require_visitor``: the same, but a demo visitor is admitted too. Only ``/ask``, ``/ask/stream`` and ``/auth/me``
  use it (tests/test_demo_api_integration.py keeps that list).
"""

import logging
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated

import argon2
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from src.api import demo
from src.api.demo import DemoVisitor
from src.auth import store
from src.auth.login import Busy, Hasher, Invalid, Locked, LoginPolicy, Success, login
from src.config import Settings, get_settings

logger = logging.getLogger(__name__)

SESSION_COOKIE = "sre_session"
DEVICE_COOKIE = "sre_device"
DEVICE_COOKIE_MAX_AGE = int(store.DEVICE_MAX_AGE.total_seconds())
REFRESH_AFTER = timedelta(days=1)
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class AuthErrorReason(StrEnum):
    """The ``detail.reason`` of every refusal here; the web UI branches on some (tests/test_web_contract.py)."""

    UNAVAILABLE = "auth_unavailable"  # 503: no AUTH_DB_PATH
    AUTH = "auth"  # 401: no live session
    ORIGIN = "origin"  # 403: a write from an origin outside AUTH_PUBLIC_ORIGINS
    INVALID = "invalid"  # 401 on login: wrong username or password
    LOCKED = "locked"  # 423 on login: too many failures
    BUSY = "busy"  # 503 on login: the password hasher's queue is full
    DEMO = "demo"  # 403: a demo visitor on a route the demo does not offer
    DEMO_UNAVAILABLE = "demo_unavailable"  # 404 on /auth/demo (demo off), 503 on /ask* (no demo agent)
    DEMO_CAP = "demo_cap"  # 429: the day's demo questions or demo sessions are spent


@dataclass
class AuthState:
    conn: sqlite3.Connection
    hasher: Hasher
    policy: LoginPolicy
    origins: frozenset[str]
    secure: bool

    def cookie_name(self, base: str) -> str:
        # __Host- needs Secure and Path=/ and no Domain: the cookie cannot be set or read by a sibling host.
        return f"__Host-{base}" if self.secure else base


def open_auth(settings: Settings) -> AuthState | None:
    """Open the accounts store, or log why login is unavailable and return None."""
    if not settings.auth_db_path:
        logger.error(
            "Login unavailable: AUTH_DB_PATH is not set. /ask, /conversations and /report answer 503 until it is."
        )
        return None
    try:
        conn = store.connect(settings.auth_db_path)
    except sqlite3.Error:
        logger.exception("Login unavailable: the accounts store at AUTH_DB_PATH does not open")
        return None
    origins = frozenset(o.strip() for o in settings.auth_public_origins.split(",") if o.strip())
    if not origins:
        logger.warning("AUTH_PUBLIC_ORIGINS is empty: every login and every write is refused with 403")
    demo.ensure_tables(conn)
    count = len(store.list_accounts(conn))
    logger.info("Login enabled: %d account(s); writes accepted from %s", count, ", ".join(sorted(origins)) or "none")
    return AuthState(
        conn=conn,
        hasher=Hasher(argon2.PasswordHasher()),
        policy=LoginPolicy(session_ttl=timedelta(days=settings.auth_session_days)),
        origins=origins,
        secure=settings.auth_cookie_secure,
    )


def _now() -> datetime:
    return datetime.now(UTC)


def _state(request: Request) -> AuthState:
    state: AuthState | None = getattr(request.app.state, "auth", None)
    if state is None:
        raise HTTPException(
            status_code=503, detail={"reason": AuthErrorReason.UNAVAILABLE, "message": "Login is not set up"}
        )
    return state


def _check_origin(request: Request, state: AuthState) -> None:
    if request.method in SAFE_METHODS:
        return
    if request.headers.get("origin") not in state.origins:
        raise HTTPException(
            status_code=403, detail={"reason": AuthErrorReason.ORIGIN, "message": "Request origin not allowed"}
        )


def _set_session_cookie(response: Response, state: AuthState, token: str, lifetime: timedelta) -> None:
    """The session cookie, kept by the browser for ``lifetime``: until the session itself ends."""
    response.set_cookie(
        state.cookie_name(SESSION_COOKIE),
        token,
        max_age=max(0, int(lifetime.total_seconds())),
        path="/",
        secure=state.secure,
        httponly=True,
        samesite="lax",
    )


def _account_session(request: Request, response: Response, state: AuthState) -> store.Account | None:
    """The signed-in account, if any; refreshes the cookie when the session slid forward."""
    token = request.cookies.get(state.cookie_name(SESSION_COOKIE))
    found = (
        store.lookup_session(state.conn, token, now=_now(), ttl=state.policy.session_ttl, refresh_after=REFRESH_AFTER)
        if token
        else None
    )
    if found is None:
        return None
    if found.refreshed and token:
        _set_session_cookie(response, state, token, found.expires_at - _now())
    request.state.account = found.account
    return found.account


def demo_enabled(request: Request) -> bool:
    return bool(getattr(request.app.state, "demo_enabled", False))


def _demo_session(request: Request, state: AuthState) -> DemoVisitor | None:
    """The demo visitor, if the demo is on and the demo cookie names a live demo session."""
    token = request.cookies.get(state.cookie_name(demo.DEMO_COOKIE))
    if not token or not demo_enabled(request):
        return None
    return demo.find_session(state.conn, token, now=_now())


def _unauthorized() -> HTTPException:
    return HTTPException(status_code=401, detail={"reason": AuthErrorReason.AUTH, "message": "Sign in to continue"})


def require_account(request: Request, response: Response) -> store.Account:
    """The signed-in account. A demo visitor gets 403 ``demo``: this route is not part of the demo."""
    state = _state(request)
    _check_origin(request, state)
    account = _account_session(request, response, state)
    if account is not None:
        return account
    if _demo_session(request, state) is not None:
        raise HTTPException(
            status_code=403, detail={"reason": AuthErrorReason.DEMO, "message": "The demo cannot do this"}
        )
    raise _unauthorized()


def require_visitor(request: Request, response: Response) -> store.Account | DemoVisitor:
    """The signed-in account or, failing that, a demo visitor. Only for the routes the demo offers."""
    state = _state(request)
    _check_origin(request, state)
    account = _account_session(request, response, state)
    if account is not None:
        return account
    visitor = _demo_session(request, state)
    if visitor is not None:
        request.state.demo_visitor = visitor
        return visitor
    raise _unauthorized()


CurrentAccount = Annotated[store.Account, Depends(require_account)]
CurrentVisitor = Annotated[store.Account | DemoVisitor, Depends(require_visitor)]


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=1024)


class AccountResponse(BaseModel):
    username: str
    demo: bool = False


class DemoAvailability(BaseModel):
    available: bool
    # Questions per client address per UTC day (DEMO_DAILY_PER_ADDRESS); the demo banner states it. None when off.
    daily_questions: int | None


router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/login", response_model=AccountResponse)
async def login_endpoint(body: LoginRequest, request: Request) -> Response:
    state = _state(request)
    _check_origin(request, state)
    now = _now()
    result = await login(
        state.conn,
        state.hasher,
        body.username,
        body.password,
        device_id=request.cookies.get(state.cookie_name(DEVICE_COOKIE)),
        now=now,
        policy=state.policy,
    )
    if isinstance(result, Success):
        response = JSONResponse({"username": result.account.username})
        _set_session_cookie(response, state, result.token, min(state.policy.session_ttl, store.SESSION_MAX_AGE))
        response.set_cookie(
            state.cookie_name(DEVICE_COOKIE),
            result.device_id,
            max_age=DEVICE_COOKIE_MAX_AGE,
            path="/",
            secure=state.secure,
            httponly=True,
            samesite="strict",
        )
        logger.info("login ok account=%s", result.account.username)
        return response
    if isinstance(result, Locked):
        logger.warning("login refused: locked for %ds", result.retry_after_seconds)
        return JSONResponse(
            {
                "detail": {
                    "reason": AuthErrorReason.LOCKED,
                    "message": "Too many failed attempts",
                    "retry_after": result.retry_after_seconds,
                }
            },
            status_code=423,
            headers={"Retry-After": str(result.retry_after_seconds)},
        )
    if isinstance(result, Busy):
        return JSONResponse(
            {"detail": {"reason": AuthErrorReason.BUSY, "message": "Try again in a moment"}},
            status_code=503,
            headers={"Retry-After": "1"},
        )
    assert isinstance(result, Invalid)
    logger.info("login failed")
    return JSONResponse(
        {"detail": {"reason": AuthErrorReason.INVALID, "message": "Wrong username or password"}}, status_code=401
    )


@router.post("/logout", status_code=204)
async def logout_endpoint(request: Request) -> Response:
    state = _state(request)
    _check_origin(request, state)
    name = state.cookie_name(SESSION_COOKIE)
    token = request.cookies.get(name)
    if token:
        store.delete_session(state.conn, token)
    demo_name = state.cookie_name(demo.DEMO_COOKIE)
    demo_token = request.cookies.get(demo_name)
    if demo_token:
        demo.end_session(state.conn, demo_token)
    response = Response(status_code=204)
    response.delete_cookie(name, path="/", secure=state.secure, httponly=True, samesite="lax")
    response.delete_cookie(demo_name, path="/", secure=state.secure, httponly=True, samesite="lax")
    return response


@router.get("/me", response_model=AccountResponse)
async def me_endpoint(visitor: CurrentVisitor) -> AccountResponse:
    return AccountResponse(username=visitor.username, demo=isinstance(visitor, DemoVisitor))


@router.get("/demo", response_model=DemoAvailability)
async def demo_availability(request: Request) -> DemoAvailability:
    """Whether the demo is on and its daily question limit. Needs no session and starts none.

    The sign-in screen offers the demo only when it is on, and the demo banner states the limit.
    """
    if not demo_enabled(request):
        return DemoAvailability(available=False, daily_questions=None)
    return DemoAvailability(available=True, daily_questions=get_settings().demo_daily_per_address)


@router.post("/demo", response_model=AccountResponse)
async def demo_endpoint(request: Request) -> Response:
    """Start an anonymous demo session (docs/demo.md). 404 unless DEMO_ENABLED; 429 past the address's day share."""
    state = _state(request)
    _check_origin(request, state)
    if not demo_enabled(request):
        raise HTTPException(
            status_code=404, detail={"reason": AuthErrorReason.DEMO_UNAVAILABLE, "message": "There is no demo here"}
        )
    token = demo.start_session(state.conn, demo.client_address(request), now=_now())
    if token is None:
        raise HTTPException(
            status_code=429, detail={"reason": AuthErrorReason.DEMO_CAP, "message": "Try the demo again tomorrow"}
        )
    response = JSONResponse({"username": "demo", "demo": True})
    response.set_cookie(
        state.cookie_name(demo.DEMO_COOKIE),
        token,
        max_age=int(demo.DEMO_SESSION_TTL.total_seconds()),
        path="/",
        secure=state.secure,
        httponly=True,
        samesite="lax",
    )
    logger.info("demo session started")
    return response
