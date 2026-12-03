"""Login routes and the session dependency for the web UI's routes (`docs/auth.md`).

- ``POST /auth/login``, ``POST /auth/logout``, ``GET /auth/me``.
- ``require_account``: the dependency on ``/ask*``, ``/conversations*`` and ``/report``. It answers 503 when login is
  not configured (no ``AUTH_DB_PATH``: fail closed), 401 without a live session, and 403 when a write (any method
  but GET/HEAD) carries an ``Origin`` outside ``AUTH_PUBLIC_ORIGINS``. SameSite=Lax alone would let sibling hosts
  of the same site send writes.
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

from src.auth import store
from src.auth.login import Busy, Hasher, Invalid, Locked, LoginPolicy, Success, login
from src.config import Settings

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


def _set_session_cookie(response: Response, state: AuthState, token: str) -> None:
    response.set_cookie(
        state.cookie_name(SESSION_COOKIE),
        token,
        max_age=int(state.policy.session_ttl.total_seconds()),
        path="/",
        secure=state.secure,
        httponly=True,
        samesite="lax",
    )


def require_account(request: Request, response: Response) -> store.Account:
    """The signed-in account; refreshes the cookie when the session slid forward."""
    state = _state(request)
    _check_origin(request, state)
    token = request.cookies.get(state.cookie_name(SESSION_COOKIE))
    found = (
        store.lookup_session(state.conn, token, now=_now(), ttl=state.policy.session_ttl, refresh_after=REFRESH_AFTER)
        if token
        else None
    )
    if found is None:
        raise HTTPException(status_code=401, detail={"reason": AuthErrorReason.AUTH, "message": "Sign in to continue"})
    if found.refreshed and token:
        _set_session_cookie(response, state, token)
    request.state.account = found.account
    return found.account


CurrentAccount = Annotated[store.Account, Depends(require_account)]


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=1024)


class AccountResponse(BaseModel):
    username: str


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
        _set_session_cookie(response, state, result.token)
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
    response = Response(status_code=204)
    response.delete_cookie(name, path="/", secure=state.secure, httponly=True, samesite="lax")
    return response


@router.get("/me", response_model=AccountResponse)
async def me_endpoint(account: CurrentAccount) -> AccountResponse:
    return AccountResponse(username=account.username)
