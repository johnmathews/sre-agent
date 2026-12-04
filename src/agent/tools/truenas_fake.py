"""A fake TrueNAS JSON-RPC server, for tests (and, later, the eval runner).

``respx`` mocks HTTP and cannot see a websocket, so the TrueNAS tools are tested against this instead: it replaces how
``truenas_rpc`` opens a connection and answers each JSON-RPC request from a table of method → answer.

    fake = FakeTruenas({"pool.query": [{"name": "tank"}]})
    with fake.installed():
        result = await truenas_pool_status.ainvoke({})
    assert fake.methods() == ["auth.login_ex", "pool.query", "pool.dataset.query"]
"""

import asyncio
import json
import ssl
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field

from src.agent.tools import truenas_rpc
from src.agent.tools.truenas_rpc import TruenasConnection


@dataclass(frozen=True)
class RpcError:
    """Answer with a JSON-RPC error, shaped like TrueNAS middleware's. ``errname=None`` sends no ``data``, as
    middleware does for protocol errors such as an unknown method."""

    reason: str
    errname: str | None = "EFAULT"
    code: int = -32001


METHOD_DOES_NOT_EXIST = RpcError("Method does not exist", errname=None, code=-32601)
"""Middleware's answer to a method the TrueNAS version does not have."""


@dataclass(frozen=True)
class Silence:
    """Never answer (the call times out)."""


@dataclass(frozen=True)
class Disconnect:
    """Close the connection instead of answering."""


Answer = object
"""A result value, an ``RpcError``, ``Silence()``, ``Disconnect()``, or a callable taking the params list and
returning one of those."""


@dataclass
class FakeTruenas:
    """Answers JSON-RPC calls from ``answers``. ``auth.login_ex`` answers ``login`` unless ``answers`` overrides it;
    a method with no answer gets the middleware's "method not found" error."""

    answers: Mapping[str, Answer] = field(default_factory=dict)
    login: str = "SUCCESS"
    connect_error: BaseException | None = None
    hang_on_close: bool = False
    """Never finish closing the connection, like a TrueNAS that does not answer the close frame."""
    requests: list[dict[str, object]] = field(default_factory=list)
    """Every request received, in order, as sent (``{"jsonrpc", "id", "method", "params"}``)."""
    connections: list[tuple[str, ssl.SSLContext, float]] = field(default_factory=list)
    """``(url, ssl_context, timeout)`` of every connection opened."""

    def methods(self) -> list[str]:
        return [str(request["method"]) for request in self.requests]

    def params(self, method: str) -> list[list[object]]:
        """The params of every call to ``method``."""
        return [request["params"] for request in self.requests if request["method"] == method]  # type: ignore[misc]

    def answer(self, method: str, params: list[object]) -> Answer:
        if method in self.answers:
            answer = self.answers[method]
        elif method == "auth.login_ex":
            answer = {"response_type": self.login}
        else:
            answer = METHOD_DOES_NOT_EXIST
        if callable(answer):
            return answer(params)  # pyright: ignore[reportUnknownVariableType]
        return answer

    async def connect(self, url: str, ssl_context: ssl.SSLContext, timeout: float) -> TruenasConnection:
        self.connections.append((url, ssl_context, timeout))
        if self.connect_error is not None:
            raise self.connect_error
        return _FakeConnection(self)

    def install(self) -> "FakeTruenas":
        """Route every ``truenas_rpc`` connection to this fake from now on. In tests, the autouse
        ``_no_real_truenas`` fixture restores the connector afterwards."""
        _ = truenas_rpc.set_connector(self.connect)
        return self

    @contextmanager
    def installed(self) -> Iterator["FakeTruenas"]:
        """Route every ``truenas_rpc`` connection to this fake while the block runs."""
        previous = truenas_rpc.set_connector(self.connect)
        try:
            yield self
        finally:
            _ = truenas_rpc.set_connector(previous)


_CLOSED = object()


class _FakeConnection:
    def __init__(self, server: FakeTruenas) -> None:
        self._server = server
        self._outbox: asyncio.Queue[object] = asyncio.Queue()

    async def send(self, message: str) -> None:
        request: dict[str, object] = json.loads(message)
        self._server.requests.append(request)
        params: list[object] = request.get("params") or []  # type: ignore[assignment]
        answer = self._server.answer(str(request["method"]), params)
        if isinstance(answer, Silence):
            return
        if isinstance(answer, Disconnect):
            self._outbox.put_nowait(_CLOSED)
            return
        response: dict[str, object] = {"jsonrpc": "2.0", "id": request["id"]}
        if isinstance(answer, RpcError):
            error: dict[str, object] = {"code": answer.code, "message": answer.reason}
            if answer.errname is not None:
                error["data"] = {
                    "error": 22,
                    "errname": answer.errname,
                    "reason": answer.reason,
                    "trace": None,
                    "extra": [],
                }
            response["error"] = error
        else:
            response["result"] = answer
        self._outbox.put_nowait(json.dumps(response))

    async def close(self) -> None:
        self._outbox.put_nowait(_CLOSED)
        if self._server.hang_on_close:
            await asyncio.Event().wait()

    async def _messages(self) -> AsyncIterator[str | bytes]:
        while (item := await self._outbox.get()) is not _CLOSED:
            yield str(item)

    def __aiter__(self) -> AsyncIterator[str | bytes]:
        return self._messages()
