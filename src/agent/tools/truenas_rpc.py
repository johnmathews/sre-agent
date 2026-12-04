"""A small TrueNAS JSON-RPC 2.0 client over ``wss://``, for the TrueNAS tools.

TrueNAS deprecated its REST API in 25.04 and removes it in 27. This client speaks the API that replaces it: JSON-RPC
2.0 over a websocket at ``wss://<host>/api/current``, logged in with ``auth.login_ex`` and an API key
(``API_KEY_PLAIN``, which needs the name of the user the key belongs to).

The key only ever travels over TLS. ``TRUENAS_URL`` may be ``https://host`` or ``wss://host``; anything else is refused
before a connection is opened, because TrueNAS revokes a key it sees sent over a plain ``ws://`` connection (it did,
on 2026-11-11).

One session is one connection and one login. Calls on a session may run concurrently: a reader task matches each
response to its request by id.
"""

import asyncio
import itertools
import json
import logging
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from typing import Protocol
from urllib.parse import urlsplit, urlunsplit

from langchain_core.tools import ToolException
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidURI

from src.config import get_settings

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 15
API_PATH = "/api/current"
MAX_MESSAGE_BYTES = 64 * 1024 * 1024
"""A pool topology, a disk list or a snapshot listing can pass the websocket library's default of 1 MiB."""
MAX_CALLS_IN_FLIGHT = 8
"""Middleware starts refusing a connection's calls past 10 in flight (error -32000, hard limit 20); stay under it."""
METHOD_NOT_FOUND = -32601
"""The JSON-RPC code middleware answers for a method this TrueNAS version does not have."""

WSS_REQUIRED_MESSAGE = "TrueNAS URL must be https (or wss); refusing to send the API key over a plain connection"
USERNAME_REQUIRED_MESSAGE = (
    "TRUENAS_USERNAME is not set: auth.login_ex needs the name of the TrueNAS user the API key belongs to"
)


class TruenasError(ToolException):
    """A TrueNAS call failed. ``str()`` is the reason, ready to show to the user; it never contains the API key."""


class TruenasMethodNotFoundError(TruenasError):
    """This TrueNAS version has no such method (JSON-RPC -32601), e.g. a method renamed between releases."""


class TruenasConnection(Protocol):
    """The part of a websocket connection this client uses (``websockets``' ``ClientConnection``, or a fake)."""

    async def send(self, message: str) -> None: ...

    async def close(self) -> None: ...

    def __aiter__(self) -> AsyncIterator[str | bytes]: ...


Connector = Callable[[str, ssl.SSLContext, float], Awaitable[TruenasConnection]]


CLOSE_TIMEOUT_SECONDS = 2
"""How long closing waits for TrueNAS's close frame (the websockets default is 10 s)."""


async def _open_websocket(url: str, ssl_context: ssl.SSLContext, timeout: float) -> TruenasConnection:
    """Open the websocket. Tests and the eval runner replace this with a fake (``truenas_fake``)."""
    return await connect(
        url,
        ssl=ssl_context,
        open_timeout=timeout,
        close_timeout=CLOSE_TIMEOUT_SECONDS,
        max_size=MAX_MESSAGE_BYTES,
    )


_connector: Connector = _open_websocket


def set_connector(connector: Connector | None) -> Connector:
    """Replace how connections are opened (``None`` restores the real websocket); returns the previous one."""
    global _connector
    previous = _connector
    _connector = connector or _open_websocket
    return previous


def truenas_ws_url(base: str) -> str:
    """The JSON-RPC endpoint for ``TRUENAS_URL``: ``https://host[/path]`` or ``wss://...`` → ``wss://host[/path]/api/current``.

    Raises ``TruenasError`` for any other scheme (``http``, ``ws``, none), before anything is sent.
    """
    parts = urlsplit(base.strip())
    if parts.scheme.lower() not in ("https", "wss") or not parts.netloc:
        raise TruenasError(WSS_REQUIRED_MESSAGE)
    path = parts.path.rstrip("/")
    if not path.endswith(API_PATH):
        path += API_PATH
    return urlunsplit(("wss", parts.netloc, path, "", ""))


def truenas_ssl_context() -> ssl.SSLContext:
    """TLS for the websocket: no certificate check by default (TrueNAS ships a self-signed certificate);
    with ``TRUENAS_VERIFY_SSL`` the system CA bundle, or ``TRUENAS_CA_CERT`` when it is set."""
    settings = get_settings()
    if not settings.truenas_verify_ssl:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context
    try:
        return ssl.create_default_context(cafile=settings.truenas_ca_cert or None)
    except (OSError, ssl.SSLError) as e:
        raise TruenasError(f"TRUENAS_CA_CERT {settings.truenas_ca_cert!r} cannot be used: {e}") from e


def _redact(text: str, secret: str) -> str:
    return text.replace(secret, "***") if secret else text


def _rpc_error_reason(method: str, error: object) -> str:
    """``TrueNAS API error: <method>: <errname> - <reason>`` from a JSON-RPC error object."""
    if not isinstance(error, dict):
        return f"TrueNAS API error: {method}: {str(error)[:500]}"
    data = error.get("data")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    data_dict: dict[str, object] = data if isinstance(data, dict) else {}  # pyright: ignore[reportUnknownVariableType]
    name = data_dict.get("errname") or error.get("code", "?")  # pyright: ignore[reportUnknownMemberType]
    reason = data_dict.get("reason") or error.get("message") or "no reason given"  # pyright: ignore[reportUnknownMemberType]
    return f"TrueNAS API error: {method}: {name} - {str(reason)[:500]}"  # pyright: ignore[reportUnknownArgumentType]


LOGIN_FAILURES: dict[str, str] = {
    "AUTH_ERR": "check TRUENAS_API_KEY, and that TRUENAS_USERNAME names the user the key belongs to",
    "EXPIRED": "the API key has expired or been revoked; create a new one in TrueNAS",
    "OTP_REQUIRED": "the user needs a one-time password; give the key to a user without two-factor login",
    "REDIRECT": "TrueNAS asks for the login on another server",
}


class TruenasClient:
    """One logged-in JSON-RPC session. Use ``truenas_session()`` to get one."""

    def __init__(self, connection: TruenasConnection, api_key: str = "") -> None:
        self._connection = connection
        self._api_key = api_key
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future[object]] = {}
        self._closed_reason: str | None = None
        self._limit = asyncio.Semaphore(MAX_CALLS_IN_FLIGHT)
        self._reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        """Hand each response to the call waiting for its id; ignore notifications (no id)."""
        try:
            async for raw in self._connection:
                try:
                    message: object = json.loads(raw)
                except ValueError:
                    logger.warning("TrueNAS sent a message that is not JSON; ignored")
                    continue
                if not isinstance(message, dict):
                    continue
                future = self._pending.get(message.get("id"))  # type: ignore[arg-type]  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
                if future is not None and not future.done():
                    future.set_result(message)
            self._closed_reason = "TrueNAS closed the connection"
        except ConnectionClosed as e:
            self._closed_reason = f"TrueNAS closed the connection ({e})"
        except Exception as e:  # the reader must fail every waiting call, never die silently
            self._closed_reason = f"TrueNAS connection failed ({type(e).__name__}: {e})"
            logger.warning("TrueNAS reader stopped: %s", self._closed_reason)
        for future in self._pending.values():
            if not future.done():
                future.set_exception(TruenasError(self._closed_reason))

    async def call(self, method: str, *params: object, timeout: float | None = None) -> object:
        """Call ``method`` and return its result. Raises ``TruenasError`` on an error, a timeout or a closed
        connection."""
        if self._closed_reason:
            raise TruenasError(self._closed_reason)
        timeout = DEFAULT_TIMEOUT_SECONDS if timeout is None else timeout
        request_id = next(self._ids)
        future: asyncio.Future[object] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        request = json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": list(params)})
        try:
            # The timeout starts once the call is sent: a call queued behind MAX_CALLS_IN_FLIGHT others does not
            # time out before TrueNAS has seen it.
            async with self._limit, asyncio.timeout(timeout):
                await self._connection.send(request)
                response = await future
        except TimeoutError as e:
            raise TruenasError(f"TrueNAS request timed out after {timeout:g}s ({method})") from e
        except ConnectionClosed as e:
            raise TruenasError(f"TrueNAS closed the connection ({e})") from e
        finally:
            _ = self._pending.pop(request_id, None)
        assert isinstance(response, dict)
        if "error" in response:
            error: object = response.get("error")  # pyright: ignore[reportUnknownMemberType]
            reason = _redact(_rpc_error_reason(method, error), self._api_key)
            if isinstance(error, dict) and error.get("code") == METHOD_NOT_FOUND:  # pyright: ignore[reportUnknownMemberType]
                raise TruenasMethodNotFoundError(reason)
            raise TruenasError(reason)
        return response.get("result")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]

    async def login(self, username: str, api_key: str) -> None:
        """``auth.login_ex`` with ``API_KEY_PLAIN``. Raises ``TruenasError`` unless TrueNAS answers ``SUCCESS``."""
        credentials = {
            "mechanism": "API_KEY_PLAIN",
            "username": username,
            "api_key": api_key,
            "login_options": {"user_info": False},
        }
        try:
            result = await self.call("auth.login_ex", credentials)
        except TruenasError as e:
            raise TruenasError(_redact(f"TrueNAS login failed: {e}", api_key)) from None
        response_type = str(result.get("response_type", "?")) if isinstance(result, dict) else "?"  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        if response_type != "SUCCESS":
            hint = LOGIN_FAILURES.get(response_type, "unexpected answer")
            raise TruenasError(f"TrueNAS login failed ({response_type}): {hint}")

    async def close(self) -> None:
        """Stop the reader, fail any call still waiting, and close the connection. A cancellation of the caller
        (for example by an enclosing ``asyncio.timeout``) still propagates."""
        _ = self._reader.cancel()
        _ = await asyncio.wait([self._reader])
        self._closed_reason = self._closed_reason or "TrueNAS session closed"
        for future in self._pending.values():
            if not future.done():
                future.set_exception(TruenasError(self._closed_reason))
        with suppress(Exception):
            # A little past websockets' own close deadline, so that one fires first and aborts the socket rather
            # than leaving it half-open; this bound is for a connection that ignores its own.
            async with asyncio.timeout(CLOSE_TIMEOUT_SECONDS + 0.5):
                await self._connection.close()


@asynccontextmanager
async def truenas_session(timeout: float | None = None) -> AsyncIterator[TruenasClient]:
    """Connect to ``TRUENAS_URL`` over ``wss://`` and log in; close the connection on exit.

    Refuses a non-TLS URL and a missing ``TRUENAS_USERNAME`` before anything is sent. Every failure is a
    ``TruenasError`` whose text names the cause.
    """
    settings = get_settings()
    url = truenas_ws_url(settings.truenas_url)
    timeout = DEFAULT_TIMEOUT_SECONDS if timeout is None else timeout
    if not settings.truenas_username:
        raise TruenasError(USERNAME_REQUIRED_MESSAGE)
    try:
        connection = await _connector(url, truenas_ssl_context(), timeout)
    except TimeoutError as e:
        raise TruenasError(f"Cannot connect to TrueNAS at {settings.truenas_url}: timed out after {timeout:g}s") from e
    except (OSError, InvalidHandshake, InvalidURI) as e:
        raise TruenasError(f"Cannot connect to TrueNAS at {settings.truenas_url}: {e}") from e
    client = TruenasClient(connection, settings.truenas_api_key)
    try:
        await client.login(settings.truenas_username, settings.truenas_api_key)
        yield client
    finally:
        await client.close()


async def truenas_call(method: str, *params: object, timeout: float | None = None) -> object:
    """One call in its own session: connect, log in, call, close."""
    async with truenas_session(timeout) as client:
        return await client.call(method, *params, timeout=timeout)


_cleanup_tasks: set[asyncio.Task[object]] = set()
"""Health checks given up at their deadline, still closing their connection (bounded by the close timeout)."""


def _forget(task: asyncio.Task[object]) -> None:
    _cleanup_tasks.discard(task)
    if not task.cancelled():
        _ = task.exception()  # retrieved, so asyncio does not log it as never retrieved


def _abandon(check: asyncio.Task[object]) -> None:
    """Cancel a health check and keep it referenced until it has finished closing."""
    _ = check.cancel()
    _cleanup_tasks.add(check)
    check.add_done_callback(_forget)


async def truenas_ping(timeout: float = 5) -> None:
    """Log in and call ``core.ping``, for the health check. Raises ``TruenasError`` unless TrueNAS answers ``pong``.

    ``timeout`` bounds the whole check (connect, login, ping and close), so a slow TrueNAS cannot hold ``/health``
    past the container's healthcheck. The check runs as a task: at the deadline it is cancelled and left to finish
    closing in the background, because cleanup that runs during a cancellation cannot be interrupted again.
    """
    check: asyncio.Task[object] = asyncio.create_task(truenas_call("core.ping", timeout=timeout))
    try:
        done, _ = await asyncio.wait([check], timeout=timeout)
    except asyncio.CancelledError:
        _abandon(check)
        raise
    if not done:
        _abandon(check)
        raise TruenasError(f"TrueNAS health check timed out after {timeout:g}s")
    result = check.result()
    if result != "pong":
        raise TruenasError(f"TrueNAS core.ping answered {str(result)[:80]!r}, not 'pong'")
