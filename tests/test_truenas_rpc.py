"""Tests for the TrueNAS JSON-RPC client (``truenas_rpc``): URL rules, TLS, login, errors, the response reader, and one
round trip over a real ``wss://`` connection."""

import asyncio
import datetime
import json
import ssl
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import InvalidHandshake

from src.agent.tools import truenas_rpc
from src.agent.tools.truenas_fake import Disconnect, FakeTruenas, RpcError, Silence
from src.agent.tools.truenas_rpc import (
    USERNAME_REQUIRED_MESSAGE,
    WSS_REQUIRED_MESSAGE,
    TruenasClient,
    TruenasError,
    TruenasMethodNotFoundError,
    truenas_call,
    truenas_ping,
    truenas_session,
    truenas_ssl_context,
    truenas_ws_url,
)

API_KEY = "1-fake-truenas-api-key"


@pytest.fixture(autouse=True)
def _use_mock_settings(mock_settings: Any) -> None:
    """Every test reads the fake settings (``truenas_url`` https://truenas.test, user ``sre-agent``)."""


@pytest.fixture
def fake() -> Iterator[FakeTruenas]:
    server = FakeTruenas({"core.ping": "pong"})
    with server.installed():
        yield server


class TestWsUrl:
    @pytest.mark.parametrize(
        ("base", "expected"),
        [
            ("https://truenas.test", "wss://truenas.test/api/current"),
            ("https://truenas.test/", "wss://truenas.test/api/current"),
            ("HTTPS://truenas.test:8443", "wss://truenas.test:8443/api/current"),
            ("wss://truenas.test", "wss://truenas.test/api/current"),
            ("wss://truenas.test/api/current", "wss://truenas.test/api/current"),
            ("https://proxy.test/truenas", "wss://proxy.test/truenas/api/current"),
            (" https://truenas.test ", "wss://truenas.test/api/current"),
        ],
    )
    def test_tls_urls_map_to_the_wss_endpoint(self, base: str, expected: str) -> None:
        assert truenas_ws_url(base) == expected

    @pytest.mark.parametrize(
        "base", ["http://truenas.test", "ws://truenas.test", "WS://truenas.test", "truenas.test", "https://", ""]
    )
    def test_anything_else_is_refused(self, base: str) -> None:
        with pytest.raises(TruenasError, match="must be https \\(or wss\\)"):
            truenas_ws_url(base)


class TestSslContext:
    def test_default_skips_verification(self) -> None:
        context = truenas_ssl_context()
        assert context.verify_mode == ssl.CERT_NONE
        assert context.check_hostname is False

    def test_verify_uses_the_system_bundle(self, mock_settings: Any) -> None:
        mock_settings.truenas_verify_ssl = True
        context = truenas_ssl_context()
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert context.check_hostname is True

    def test_verify_with_custom_ca(self, mock_settings: Any, tmp_path: Path) -> None:
        cert, _ = _self_signed(tmp_path)
        mock_settings.truenas_verify_ssl = True
        mock_settings.truenas_ca_cert = str(cert)
        context = truenas_ssl_context()
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert context.cert_store_stats()["x509"] == 1


class TestCaCert:
    def test_unreadable_ca_file_is_named(self, mock_settings: Any, tmp_path: Path) -> None:
        missing = tmp_path / "nas-ca.pem"
        mock_settings.truenas_verify_ssl = True
        mock_settings.truenas_ca_cert = str(missing)
        with pytest.raises(TruenasError, match=f"TRUENAS_CA_CERT '{missing}' cannot be used"):
            truenas_ssl_context()


class TestSession:
    async def test_refuses_plain_url_before_connecting(self, fake: FakeTruenas, mock_settings: Any) -> None:
        mock_settings.truenas_url = "ws://truenas.test"
        with pytest.raises(TruenasError) as caught:
            async with truenas_session():
                pass
        assert str(caught.value) == WSS_REQUIRED_MESSAGE
        assert fake.connections == []

    async def test_refuses_missing_username_before_connecting(self, fake: FakeTruenas, mock_settings: Any) -> None:
        mock_settings.truenas_username = ""
        with pytest.raises(TruenasError, match=USERNAME_REQUIRED_MESSAGE):
            await truenas_call("core.ping")
        assert fake.connections == []

    async def test_one_call_logs_in_then_calls(self, fake: FakeTruenas) -> None:
        assert await truenas_call("core.ping") == "pong"
        assert fake.methods() == ["auth.login_ex", "core.ping"]
        assert fake.requests[1] == {"jsonrpc": "2.0", "id": 2, "method": "core.ping", "params": []}

    async def test_connection_gets_tls_context_and_timeout(self, fake: FakeTruenas) -> None:
        await truenas_call("core.ping", timeout=7)
        url, context, timeout = fake.connections[0]
        assert url == "wss://truenas.test/api/current"
        assert isinstance(context, ssl.SSLContext)
        assert timeout == 7

    @pytest.mark.parametrize(
        ("error", "text"),
        [
            (TimeoutError(), "Cannot connect to TrueNAS at https://truenas.test: timed out after 15s"),
            (ConnectionRefusedError(61, "Connection refused"), "Cannot connect to TrueNAS at https://truenas.test:"),
            (InvalidHandshake("bad handshake"), "Cannot connect to TrueNAS at https://truenas.test: bad handshake"),
        ],
    )
    async def test_connect_failures_name_the_url(self, error: BaseException, text: str) -> None:
        with FakeTruenas(connect_error=error).installed(), pytest.raises(TruenasError) as caught:
            await truenas_call("core.ping")
        assert str(caught.value).startswith(text)

    async def test_rpc_error_names_method_errname_and_reason(self) -> None:
        server = FakeTruenas({"pool.query": RpcError("[EACCES] Not authorized", errname="EACCES")})
        with server.installed(), pytest.raises(TruenasError) as caught:
            await truenas_call("pool.query")
        assert str(caught.value) == "TrueNAS API error: pool.query: EACCES - [EACCES] Not authorized"

    async def test_unknown_method_is_its_own_error(self, fake: FakeTruenas) -> None:
        with pytest.raises(TruenasMethodNotFoundError) as caught:
            await truenas_call("no.such.method")
        assert str(caught.value) == "TrueNAS API error: no.such.method: -32601 - Method does not exist"

    async def test_login_error_never_echoes_the_key(self) -> None:
        server = FakeTruenas({"auth.login_ex": RpcError(f"bad credential {API_KEY}", errname="EINVAL")})
        with server.installed(), pytest.raises(TruenasError) as caught:
            await truenas_call("core.ping")
        message = str(caught.value)
        assert message.startswith("TrueNAS login failed: TrueNAS API error: auth.login_ex: EINVAL")
        assert API_KEY not in message
        assert "***" in message

    async def test_call_error_never_echoes_the_key(self) -> None:
        with FakeTruenas({"core.ping": RpcError(f"saw {API_KEY}")}).installed(), pytest.raises(TruenasError) as caught:
            await truenas_call("core.ping")
        assert API_KEY not in str(caught.value)

    async def test_disconnect_fails_the_waiting_call(self) -> None:
        with FakeTruenas({"core.ping": Disconnect()}).installed(), pytest.raises(TruenasError) as caught:
            await truenas_call("core.ping")
        assert str(caught.value) == "TrueNAS closed the connection"

    async def test_concurrent_calls_on_one_session_each_get_their_answer(self) -> None:
        server = FakeTruenas({"echo": lambda params: params[0]})
        with server.installed():
            async with truenas_session() as client:
                results = await asyncio.gather(*(client.call("echo", n) for n in range(20)))
        assert results == list(range(20))
        assert len(server.connections) == 1

    async def test_real_connector_sets_short_close_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: dict[str, Any] = {}

        async def fake_connect(url: str, **kwargs: Any) -> Any:
            seen.update(kwargs, url=url)
            return object()

        monkeypatch.setattr(truenas_rpc, "connect", fake_connect)
        await truenas_rpc._open_websocket("wss://truenas.test/api/current", truenas_ssl_context(), 7)  # pyright: ignore[reportPrivateUsage]
        assert seen["close_timeout"] == truenas_rpc.CLOSE_TIMEOUT_SECONDS == 2
        assert seen["open_timeout"] == 7
        assert seen["max_size"] == truenas_rpc.MAX_MESSAGE_BYTES

    async def test_timeout_starts_after_the_call_leaves_the_queue(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(truenas_rpc, "MAX_CALLS_IN_FLIGHT", 1)
        server = FakeTruenas({"slow": Silence(), "fast": "ok"})
        with server.installed():
            async with truenas_session() as client:
                slow, fast = await asyncio.gather(
                    client.call("slow", timeout=0.2), client.call("fast", timeout=0.1), return_exceptions=True
                )
        assert isinstance(slow, TruenasError)
        assert fast == "ok"  # it waited ~0.2 s for the slot, longer than its own 0.1 s

    def test_set_connector_none_restores_the_real_websocket(self) -> None:
        previous = truenas_rpc.set_connector(None)
        try:
            assert truenas_rpc._connector is truenas_rpc._open_websocket  # pyright: ignore[reportPrivateUsage]
        finally:
            _ = truenas_rpc.set_connector(previous)


class _ScriptedConnection:
    """A connection that sends ``script`` (raw frames) after the first request, for the reader's edge cases."""

    def __init__(self, script: list[str]) -> None:
        self._script = script
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []

    async def send(self, message: str) -> None:
        request = json.loads(message)
        self.sent.append(request)
        for frame in self._script:
            self._queue.put_nowait(frame.replace("{id}", str(request["id"])))

    async def close(self) -> None:
        self._queue.put_nowait(None)

    async def _frames(self) -> AsyncIterator[str | bytes]:
        while (frame := await self._queue.get()) is not None:
            yield frame

    def __aiter__(self) -> AsyncIterator[str | bytes]:
        return self._frames()


class TestReader:
    async def test_skips_non_json_notifications_and_other_ids(self) -> None:
        connection = _ScriptedConnection(
            [
                "not json",
                '["a", "list"]',
                '{"jsonrpc": "2.0", "method": "collection_update", "params": {}}',
                '{"jsonrpc": "2.0", "id": 999, "result": "someone else"}',
                '{"jsonrpc": "2.0", "id": {id}, "result": "mine"}',
            ]
        )
        client = TruenasClient(connection)
        try:
            assert await client.call("x") == "mine"
        finally:
            await client.close()

    async def test_a_closed_session_refuses_new_calls(self) -> None:
        connection = _ScriptedConnection([])
        client = TruenasClient(connection)
        await connection.close()
        await asyncio.sleep(0)
        with pytest.raises(TruenasError, match="TrueNAS closed the connection"):
            await client.call("x")
        await client.close()

    async def test_close_fails_a_call_still_waiting(self) -> None:
        client = TruenasClient(_ScriptedConnection([]))
        waiting = asyncio.create_task(client.call("x", timeout=30))
        await asyncio.sleep(0.01)
        await client.close()
        with pytest.raises(TruenasError, match="TrueNAS session closed"):
            await waiting

    async def test_close_lets_the_callers_cancellation_through(self) -> None:
        server = FakeTruenas(hang_on_close=True)
        client = TruenasClient(await server.connect("wss://truenas.test/api/current", truenas_ssl_context(), 1))
        closing = asyncio.create_task(client.close())
        await asyncio.sleep(0.01)
        _ = closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing

    async def test_reader_failure_fails_waiting_calls(self) -> None:
        class Broken(_ScriptedConnection):
            async def _frames(self) -> AsyncIterator[str | bytes]:
                await self._queue.get()
                raise RuntimeError("socket exploded")
                yield ""  # pragma: no cover

        connection = Broken(["anything"])
        client = TruenasClient(connection)
        with pytest.raises(TruenasError, match="TrueNAS connection failed \\(RuntimeError: socket exploded\\)"):
            await client.call("x")
        await client.close()


class TestPing:
    async def test_whole_check_is_bounded_even_when_close_hangs(self) -> None:
        """connect + login + ping + close share one budget, so /health never waits past it (finding 4)."""
        server = FakeTruenas({"core.ping": Silence()}, hang_on_close=True)
        start = asyncio.get_running_loop().time()
        with server.installed(), pytest.raises(TruenasError, match="TrueNAS health check timed out after 0.2s"):
            await truenas_ping(timeout=0.2)
        assert asyncio.get_running_loop().time() - start < 1

    async def test_bounded_when_only_close_hangs(self) -> None:
        server = FakeTruenas({"core.ping": "pong"}, hang_on_close=True)
        with server.installed(), pytest.raises(TruenasError, match="timed out after 0.2s"):
            await truenas_ping(timeout=0.2)

    async def test_a_cancelled_caller_leaves_the_check_referenced_until_it_closes(self) -> None:
        server = FakeTruenas({"core.ping": Silence()})
        with server.installed():
            caller = asyncio.create_task(truenas_ping(timeout=5))
            await asyncio.sleep(0.05)
            _ = caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
            assert len(truenas_rpc._cleanup_tasks) == 1  # pyright: ignore[reportPrivateUsage]
            await asyncio.wait(list(truenas_rpc._cleanup_tasks))  # pyright: ignore[reportPrivateUsage]
        assert truenas_rpc._cleanup_tasks == set()  # pyright: ignore[reportPrivateUsage]

    async def test_pong_is_healthy(self, fake: FakeTruenas) -> None:
        await truenas_ping()
        assert fake.methods() == ["auth.login_ex", "core.ping"]

    async def test_anything_else_is_not(self) -> None:
        with FakeTruenas({"core.ping": "nope"}).installed(), pytest.raises(TruenasError, match="answered 'nope'"):
            await truenas_ping()


# --- One real round trip: websockets over TLS, against a tiny JSON-RPC server ---


def _self_signed(directory: Path) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = directory / "cert.pem", directory / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return cert_path, key_path


@pytest.mark.integration
class TestRealWebsocket:
    async def test_login_and_call_over_wss(self, mock_settings: Any, tmp_path: Path) -> None:
        cert, key = _self_signed(tmp_path)
        server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_tls.load_cert_chain(cert, key)
        seen: list[tuple[str, dict[str, Any]]] = []

        async def handler(connection: ServerConnection) -> None:
            path = connection.request.path if connection.request else ""
            async for raw in connection:
                request = json.loads(raw)
                seen.append((path, request))
                result: object = {"response_type": "SUCCESS"} if request["method"] == "auth.login_ex" else "pong"
                await connection.send(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}))

        _ = truenas_rpc.set_connector(None)  # the real websocket; conftest restores its refusing fake afterwards
        async with serve(handler, "localhost", 0, ssl=server_tls) as server:
            port = next(iter(server.sockets)).getsockname()[1]
            mock_settings.truenas_url = f"https://localhost:{port}"
            mock_settings.truenas_verify_ssl = True
            mock_settings.truenas_ca_cert = str(cert)

            await truenas_ping()

        assert [(path, request["method"]) for path, request in seen] == [
            ("/api/current", "auth.login_ex"),
            ("/api/current", "core.ping"),
        ]
        assert seen[0][1]["params"][0]["username"] == "sre-agent"
