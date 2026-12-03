"""Login and the session requirement through the real app (no signed-in override)."""

from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import argon2
import pytest
from fastapi.testclient import TestClient

from src.auth import store

pytestmark = [pytest.mark.integration, pytest.mark.real_auth]

ORIGIN = "https://sre.example.test"
FAST = partial(argon2.PasswordHasher, time_cost=1, memory_cost=8, parallelism=1)
PASSWORD = "correct horse battery"


def _client(settings: Any) -> Generator[TestClient]:
    with (
        patch("src.api.main.build_agent", return_value=MagicMock(name="agent")),
        patch("src.api.auth.argon2.PasswordHasher", FAST),
    ):
        from src.api.main import app

        with TestClient(app, base_url="https://testserver") as tc:
            yield tc


@pytest.fixture
def auth_settings(mock_settings: Any, tmp_path: Path) -> Any:
    db = tmp_path / "auth.db"
    conn = store.connect(str(db))
    store.create_account(conn, "owner", FAST().hash(PASSWORD), now=datetime.now(UTC))
    conn.close()
    mock_settings.auth_db_path = str(db)
    mock_settings.auth_public_origins = ORIGIN
    mock_settings.conversation_history_dir = str(tmp_path / "conversations")
    (tmp_path / "conversations").mkdir()
    return mock_settings


@pytest.fixture
def client(auth_settings: Any) -> Generator[TestClient]:
    yield from _client(auth_settings)


def _login(client: TestClient, password: str = PASSWORD, origin: str | None = ORIGIN) -> Any:
    headers = {"Origin": origin} if origin else {}
    return client.post("/auth/login", json={"username": "owner", "password": password}, headers=headers)


class TestFailClosed:
    @pytest.fixture
    def client(self, mock_settings: Any) -> Generator[TestClient]:
        yield from _client(mock_settings)

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/conversations"),
            ("GET", "/conversations/search?q=x"),
            ("GET", "/conversations/abcd1234"),
            ("POST", "/ask"),
            ("POST", "/ask/stream"),
            ("POST", "/report"),
            ("GET", "/auth/me"),
            ("POST", "/auth/login"),
        ],
    )
    def test_protected_routes_answer_503_without_auth_db(self, client: TestClient, method: str, path: str) -> None:
        body = {"username": "owner", "password": "x"} if path == "/auth/login" else {"question": "hi"}
        resp = client.request(method, path, json=body if method == "POST" else None, headers={"Origin": ORIGIN})
        assert resp.status_code == 503
        assert resp.json()["detail"]["reason"] == "auth_unavailable"

    def test_health_stays_open(self, client: TestClient) -> None:
        assert client.get("/health").status_code == 200

    def test_startup_logs_why(self, mock_settings: Any, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level("ERROR"):
            for _ in _client(mock_settings):
                pass
        assert "AUTH_DB_PATH is not set" in caplog.text


class TestSessionRequired:
    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/conversations"),
            ("GET", "/conversations/search?q=x"),
            ("GET", "/conversations/abcd1234"),
            ("DELETE", "/conversations/abcd1234"),
            ("PATCH", "/conversations/abcd1234"),
            ("POST", "/ask"),
            ("POST", "/ask/stream"),
            ("POST", "/report"),
            ("GET", "/auth/me"),
        ],
    )
    def test_401_without_a_session(self, client: TestClient, method: str, path: str) -> None:
        resp = client.request(method, path, json={"question": "hi", "title": "t"}, headers={"Origin": ORIGIN})
        assert resp.status_code == 401
        assert resp.json()["detail"]["reason"] == "auth"

    def test_a_forged_cookie_is_401(self, client: TestClient) -> None:
        client.cookies.set("__Host-sre_session", "not-a-session")
        assert client.get("/conversations").status_code == 401


class TestLogin:
    def test_login_sets_hardened_cookies_and_opens_the_routes(self, client: TestClient) -> None:
        resp = _login(client)
        assert resp.status_code == 200
        assert resp.json() == {"username": "owner"}
        cookies = {c.split("=", 1)[0]: c.lower() for c in resp.headers.get_list("set-cookie")}
        session = cookies["__Host-sre_session"]
        for attr in ("httponly", "secure", "path=/", "samesite=lax", "max-age=2592000"):
            assert attr in session
        assert "samesite=strict" in cookies["__Host-sre_device"]
        assert client.get("/conversations").status_code == 200
        assert client.get("/auth/me").json() == {"username": "owner", "demo": False}

    def test_wrong_password_is_401_invalid(self, client: TestClient) -> None:
        resp = _login(client, password="nope")
        assert resp.status_code == 401
        assert resp.json()["detail"]["reason"] == "invalid"
        assert "set-cookie" not in resp.headers

    @pytest.mark.parametrize("origin", [None, "https://evil.example.test", "http://sre.example.test"])
    def test_login_from_another_origin_is_403(self, client: TestClient, origin: str | None) -> None:
        resp = _login(client, origin=origin)
        assert resp.status_code == 403
        assert resp.json()["detail"]["reason"] == "origin"

    def test_logout_ends_the_session(self, client: TestClient) -> None:
        _login(client)
        resp = client.post("/auth/logout", headers={"Origin": ORIGIN})
        assert resp.status_code == 204
        assert client.get("/auth/me").status_code == 401

    def test_logout_needs_the_origin(self, client: TestClient) -> None:
        _login(client)
        assert client.post("/auth/logout").status_code == 403
        assert client.get("/auth/me").status_code == 200


class TestWritesNeedOrigin:
    @pytest.mark.parametrize(
        ("method", "path"),
        [("POST", "/ask"), ("POST", "/ask/stream"), ("DELETE", "/conversations/abcd1234"), ("POST", "/report")],
    )
    def test_signed_in_write_without_origin_is_403(self, client: TestClient, method: str, path: str) -> None:
        _login(client)
        resp = client.request(method, path, json={"question": "hi"}, headers={"Origin": "https://other.example.test"})
        assert resp.status_code == 403

    def test_signed_in_read_needs_no_origin(self, client: TestClient) -> None:
        _login(client)
        assert client.get("/conversations").status_code == 200


class TestLockout:
    def test_locked_after_five_failures_with_retry_after(self, client: TestClient) -> None:
        codes = [_login(client, password="guess").status_code for _ in range(5)]
        assert codes == [401, 401, 401, 401, 423]
        resp = _login(client)
        assert resp.status_code == 423
        assert resp.json()["detail"]["reason"] == "locked"
        assert 0 < int(resp.headers["Retry-After"]) <= 900

    def test_a_stranger_locks_new_browsers_but_not_the_owners_known_one(self, client: TestClient) -> None:
        assert _login(client).status_code == 200
        client.post("/auth/logout", headers={"Origin": ORIGIN})
        owners_browser = dict(client.cookies)  # what the owner's browser keeps: the device cookie
        assert "__Host-sre_device" in owners_browser

        client.cookies.clear()  # a stranger's browser
        for _ in range(6):
            _login(client, password="guess")
        assert _login(client).status_code == 423  # right password, new browser: locked

        client.cookies.clear()
        for name, value in owners_browser.items():
            client.cookies.set(name, value)
        # The owner's browser carries its device cookie, so its own counter applies.
        assert _login(client).status_code == 200


class TestSlidingSession:
    def test_a_session_used_after_a_day_slides_and_resends_the_cookie(self, client: TestClient) -> None:
        _login(client)
        assert "set-cookie" not in client.get("/auth/me").headers  # fresh: nothing to refresh

        later = datetime.now(UTC) + timedelta(days=2)
        with patch("src.api.auth._now", return_value=later):
            resp = client.get("/auth/me")
        assert resp.status_code == 200
        cookie = resp.headers["set-cookie"].lower()
        assert cookie.startswith("__host-sre_session=")
        assert "max-age=2592000" in cookie

    def test_an_expired_session_is_401(self, client: TestClient) -> None:
        _login(client)
        with patch("src.api.auth._now", return_value=datetime.now(UTC) + timedelta(days=31)):
            assert client.get("/auth/me").status_code == 401

    def test_a_session_ends_ninety_days_after_sign_in_however_often_used(self, client: TestClient) -> None:
        _login(client)
        signed_in = datetime.now(UTC)
        for day in (25, 50, 75):
            with patch("src.api.auth._now", return_value=signed_in + timedelta(days=day)):
                assert client.get("/auth/me").status_code == 200
        # Near the cap the refreshed cookie lasts only until it: about 5 days, not 30.
        with patch("src.api.auth._now", return_value=signed_in + timedelta(days=85)):
            resp = client.get("/auth/me")
        assert resp.status_code == 200
        max_age = int(resp.headers["set-cookie"].lower().split("max-age=")[1].split(";")[0])
        assert 5 * 86400 - 120 <= max_age <= 5 * 86400
        with patch("src.api.auth._now", return_value=signed_in + timedelta(days=90, minutes=1)):
            assert client.get("/auth/me").status_code == 401


def test_a_full_hasher_queue_answers_503_busy(client: TestClient) -> None:
    from src.auth.login import Busy

    with patch("src.api.auth.login", AsyncMock(return_value=Busy())):
        resp = _login(client)
    assert resp.status_code == 503
    assert resp.json()["detail"]["reason"] == "busy"
    assert resp.headers["Retry-After"] == "1"


class TestApiDocs:
    def test_docs_are_off_by_default(self, client: TestClient) -> None:
        for path in ("/openapi.json", "/docs", "/redoc"):
            assert client.get(path).status_code == 404

    def test_docs_on_when_enabled_and_gone_after_shutdown(self, auth_settings: Any) -> None:
        auth_settings.api_docs_enabled = True
        for c in _client(auth_settings):
            assert c.get("/openapi.json").status_code == 200
            assert c.get("/docs").status_code == 200
        auth_settings.api_docs_enabled = False
        for c in _client(auth_settings):
            assert c.get("/openapi.json").status_code == 404


# Routes that answer without a session, each with its own reason. Every other route must depend on require_account.
PUBLIC_ROUTES = {
    ("GET", "/metrics"),  # Prometheus, on the server port only (the UI's nginx does not forward it)
    ("GET", "/health"),  # the UI's health badge and Gatus
    ("POST", "/auth/login"),
    ("POST", "/auth/logout"),
    ("POST", "/auth/demo"),  # starts an anonymous demo session; Origin checked, 404 unless DEMO_ENABLED (docs/demo.md)
    ("GET", "/auth/demo"),  # says whether the demo is on, for the sign-in screen; reads nothing else
    ("GET", "/upgrades/batches/{batch_id}"),  # Access JWT + approver list + single-use token (src/api/upgrades.py)
    ("POST", "/upgrades/batches/{batch_id}/view"),
    ("POST", "/upgrades/batches/{batch_id}"),
    ("POST", "/incidents/gatus"),  # bearer token (src/api/incidents.py)
    ("GET", "/openapi.json"),  # 404 unless API_DOCS_ENABLED, which production never sets
    ("GET", "/docs"),
    ("GET", "/redoc"),
}


# Entries of app.routes that are not FastAPI routes (mounts, websockets, plain Starlette routes). Each answers without
# the session dependency, so each is listed with what guards it. Anything else of that kind fails the census.
OTHER_ROUTES = {
    ("Mount", "/mcp"),  # Cloudflare Access JWT checked in-app (src/api/mcp_access.py, docs/mcp-clients.md)
}


def _census(app: Any, require: Any) -> tuple[list[tuple[str, str]], set[tuple[str, str]]]:
    """(unguarded entries, every entry seen) over all of ``app.routes``, walking into included routers."""
    from fastapi.routing import APIRoute

    unguarded: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def walk(routes: list[Any]) -> None:
        for route in routes:
            inner = getattr(route, "original_router", None)
            if inner is not None:  # include_router() wrapper: its routes are on the original router
                walk(list(inner.routes))
                continue
            if isinstance(route, APIRoute):
                for method in sorted(route.methods):
                    key = (method, route.path)
                    seen.add(key)
                    if key not in PUBLIC_ROUTES and not _depends_on(route.dependant, require):
                        unguarded.append(key)
                continue
            key = (type(route).__name__, str(getattr(route, "path", repr(route))))
            seen.add(key)
            if key not in OTHER_ROUTES:
                unguarded.append(key)

    walk(list(app.routes))
    return unguarded, seen


def _depends_on(dependant: Any, target: Any) -> bool:
    """``target`` is one dependency or a tuple of them."""
    targets = target if isinstance(target, tuple) else (target,)
    return any(any(d.call is t for t in targets) or _depends_on(d, target) for d in dependant.dependencies)


def test_every_route_needs_a_session_or_is_listed_public() -> None:
    """A census: a new route fails here until it requires a session or joins PUBLIC_ROUTES / OTHER_ROUTES."""
    from src.api.auth import require_account, require_visitor
    from src.api.main import app

    unguarded, seen = _census(app, (require_account, require_visitor))
    assert not unguarded, f"routes with no session check and no PUBLIC_ROUTES/OTHER_ROUTES entry: {unguarded}"
    listed = PUBLIC_ROUTES | OTHER_ROUTES
    assert seen >= listed, f"listed routes that no longer exist: {listed - seen}"


def test_the_census_sees_mounts_websockets_and_plain_routes() -> None:
    """The census must not pass an open endpoint just because it is not a FastAPI route."""
    from fastapi import APIRouter, Depends, FastAPI, WebSocket
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route

    def require() -> None: ...

    async def ws(websocket: WebSocket) -> None: ...

    async def plain(request: Any) -> PlainTextResponse:
        return PlainTextResponse("open")

    scratch = FastAPI()
    scratch.mount("/files", FastAPI())
    scratch.add_api_websocket_route("/ws", ws)
    scratch.router.routes.append(Route("/plain", plain))
    scratch.get("/open")(lambda: None)
    scratch.get("/guarded", dependencies=[Depends(require)])(lambda: None)
    included = APIRouter()
    included.get("/inner-open")(lambda: None)
    scratch.include_router(included)

    unguarded, _ = _census(scratch, require)
    names = {path for _, path in unguarded}
    assert {"/files", "/ws", "/plain", "/open", "/inner-open"} <= names
    assert "/guarded" not in names
