"""The public demo through the real app: the anonymous demo session, refused routes, caps and the demo agent."""

from collections.abc import AsyncIterator, Generator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.config import demo_request

pytestmark = [pytest.mark.integration, pytest.mark.real_auth]

ORIGIN = "https://sre.example.test"
DEMO_AGENT = MagicMock(name="demo-agent")


@pytest.fixture
def demo_settings(mock_settings: Any, tmp_path: Path) -> Any:
    mock_settings.auth_db_path = str(tmp_path / "auth.db")
    mock_settings.auth_public_origins = ORIGIN
    mock_settings.demo_enabled = True
    mock_settings.demo_fixture_url = "http://demo-fixtures.test:8099"
    mock_settings.demo_anthropic_api_key = "sk-ant-demo-key"
    mock_settings.demo_daily_per_address = 3
    mock_settings.demo_daily_total = 5
    return mock_settings


def _client(demo_agent: Any = DEMO_AGENT) -> Generator[TestClient]:
    with (
        patch("src.api.main.build_agent", return_value=MagicMock(name="agent")),
        patch("src.api.main.build_demo_agent", return_value=demo_agent),
    ):
        from src.api.main import app

        with TestClient(app, base_url="https://testserver") as tc:
            yield tc


@pytest.fixture
def client(demo_settings: Any) -> Generator[TestClient]:
    yield from _client()


def _start_demo(client: TestClient, address: str = "203.0.113.7") -> Any:
    return client.post("/auth/demo", headers={"Origin": ORIGIN, "CF-Connecting-IP": address})


def _ask(client: TestClient, path: str = "/ask", address: str = "203.0.113.7") -> Any:
    return client.post(
        path, json={"question": "Is the NAS healthy?"}, headers={"Origin": ORIGIN, "CF-Connecting-IP": address}
    )


class TestDemoSession:
    def test_starting_the_demo_needs_no_login(self, client: TestClient) -> None:
        resp = _start_demo(client)
        assert resp.status_code == 200
        assert resp.json() == {"username": "demo", "demo": True}
        assert client.get("/auth/me").json() == {"username": "demo", "demo": True}

    def test_off_unless_demo_enabled(self, demo_settings: Any) -> None:
        demo_settings.demo_enabled = False
        for tc in _client(None):
            assert _start_demo(tc).status_code == 404
            assert tc.get("/auth/demo").json() == {"available": False, "daily_questions": None}

    def test_the_sign_in_screen_can_ask_whether_the_demo_is_on(self, client: TestClient) -> None:
        # Needs no session and starts none: the sign-in screen asks before anyone has one.
        resp = client.get("/auth/demo")
        assert resp.status_code == 200
        assert resp.json() == {"available": True, "daily_questions": 3}
        assert not resp.cookies
        assert client.get("/auth/me").status_code == 401

    def test_a_demo_session_ends_when_the_demo_is_turned_off(self, demo_settings: Any) -> None:
        for tc in _client():
            assert _start_demo(tc).status_code == 200
            cookies = dict(tc.cookies)
        demo_settings.demo_enabled = False
        for tc in _client(None):
            tc.cookies.update(cookies)
            assert tc.get("/auth/me").status_code == 401

    def test_needs_an_allowed_origin(self, client: TestClient) -> None:
        assert client.post("/auth/demo", headers={"Origin": "https://evil.test"}).status_code == 403

    def test_logout_ends_the_demo_session(self, client: TestClient) -> None:
        _start_demo(client)
        assert client.post("/auth/logout", headers={"Origin": ORIGIN}).status_code == 204
        assert client.get("/auth/me").status_code == 401

    def test_demo_sessions_per_address_are_capped(self, client: TestClient) -> None:
        codes = [_start_demo(client, "198.51.100.9").status_code for _ in range(21)]
        assert codes[:20] == [200] * 20
        assert codes[20] == 429


class TestRefusedRoutes:
    def test_every_account_route_refuses_the_demo(self, client: TestClient) -> None:
        """Every route behind require_account answers 403 "demo" to a demo visitor (the census below lists them)."""
        from src.api.auth import require_account
        from src.api.main import app
        from tests.test_auth_api_integration import _census

        _start_demo(client)
        _, seen = _census(app, require_account)
        guarded = sorted(
            (method, path)
            for method, path in seen
            if method not in ("Mount",) and _guarded_by(app, method, path, require_account)
        )
        assert ("POST", "/report") in guarded
        assert ("GET", "/conversations") in guarded
        for method, path in guarded:
            url = path.replace("{session_id}", "abcd1234")
            resp = client.request(
                method, url, json={"title": "x"} if method == "PATCH" else None, headers={"Origin": ORIGIN}
            )
            assert resp.status_code == 403, (method, path, resp.status_code)
            assert resp.json()["detail"]["reason"] == "demo"

    def test_only_ask_and_me_admit_the_demo(self) -> None:
        """A census of the routes a demo visitor may use: a new one fails here until it is listed."""
        from src.api.auth import require_visitor
        from src.api.main import app
        from tests.test_auth_api_integration import _census

        _, seen = _census(app, require_visitor)
        admitting = {key for key in seen if key[0] != "Mount" and _guarded_by(app, key[0], key[1], require_visitor)}
        assert admitting == {("POST", "/ask"), ("POST", "/ask/stream"), ("GET", "/auth/me")}


def _guarded_by(app: Any, method: str, path: str, dependency: Any) -> bool:
    from fastapi.routing import APIRoute

    from tests.test_auth_api_integration import _depends_on

    def walk(routes: list[Any]) -> bool:
        for route in routes:
            inner = getattr(route, "original_router", None)
            if inner is not None and walk(list(inner.routes)):
                return True
            if isinstance(route, APIRoute) and route.path == path and method in route.methods:
                return _depends_on(route.dependant, dependency)
        return False

    return walk(list(app.routes))


class TestAskAsTheDemo:
    def test_runs_the_demo_agent_in_the_demo_context_with_no_history(self, client: TestClient) -> None:
        seen: list[tuple[Any, bool]] = []

        async def agent(which: Any, *_: Any, **__: Any) -> str:
            seen.append((which, demo_request.get()))
            return "Pool tank is healthy."

        _start_demo(client)
        with patch("src.api.main.invoke_agent", agent):
            resp = _ask(client)
        assert resp.status_code == 200
        assert seen == [(DEMO_AGENT, True)]

    def test_the_stream_runs_in_the_demo_context(self, client: TestClient) -> None:
        seen: list[tuple[Any, bool]] = []

        async def stream(which: Any, *_: Any, **__: Any) -> AsyncIterator[dict[str, str]]:
            seen.append((which, demo_request.get()))
            yield {"type": "answer", "content": "done"}

        _start_demo(client)
        with patch("src.api.main.stream_agent", stream):
            resp = _ask(client, "/ask/stream")
        assert resp.status_code == 200
        assert seen == [(DEMO_AGENT, True)]

    def test_no_demo_agent_means_503_never_the_production_agent(self, demo_settings: Any) -> None:
        agent = AsyncMock(return_value="x")
        for tc in _client(None):
            _start_demo(tc)
            with patch("src.api.main.invoke_agent", agent):
                resp = _ask(tc)
        assert resp.status_code == 503
        assert resp.json()["detail"]["reason"] == "demo_unavailable"
        agent.assert_not_awaited()

    @pytest.mark.parametrize("path", ["/ask", "/ask/stream"])
    def test_the_per_address_cap_stops_questions_before_the_agent(self, client: TestClient, path: str) -> None:
        agent = AsyncMock(return_value="x")
        _start_demo(client)
        with patch("src.api.main.invoke_agent", agent), patch("src.api.main.stream_agent", MagicMock()) as stream:
            codes = [_ask(client, path).status_code for _ in range(4)]
        assert codes[3] == 429
        assert agent.await_count + stream.call_count == 3
        assert _ask(client, path, "203.0.113.8").status_code != 429  # another address has its own count

    def test_the_daily_total_caps_every_address_together(self, client: TestClient) -> None:
        agent = AsyncMock(return_value="x")
        _start_demo(client)
        with patch("src.api.main.invoke_agent", agent):
            codes = [_ask(client, address=f"203.0.113.{i}").status_code for i in range(6)]
        assert codes == [200] * 5 + [429]
        assert agent.await_count == 5

    def test_without_a_client_address_every_visitor_shares_one_count(self, client: TestClient) -> None:
        agent = AsyncMock(return_value="x")
        _start_demo(client)
        with patch("src.api.main.invoke_agent", agent):
            codes = [
                client.post("/ask", json={"question": "q"}, headers={"Origin": ORIGIN}).status_code for _ in range(4)
            ]
            spoofed = client.post(
                "/ask", json={"question": "q"}, headers={"Origin": ORIGIN, "CF-Connecting-IP": "not-an-address"}
            )
        assert codes == [200, 200, 200, 429]
        assert spoofed.status_code == 429  # an unparseable header counts as no address


class TestDemoErrorsSayNothing:
    def test_ask_hides_the_exception(self, client: TestClient) -> None:
        _start_demo(client)
        boom = AsyncMock(side_effect=RuntimeError("token REAL-secret at http://prometheus.real"))
        with patch("src.api.main.invoke_agent", boom):
            resp = _ask(client)
        assert resp.status_code == 500
        assert "REAL-secret" not in resp.text
        assert "prometheus.real" not in resp.text

    def test_the_stream_hides_the_exception(self, client: TestClient) -> None:
        async def boom(*_: Any, **__: Any) -> AsyncIterator[dict[str, str]]:
            raise RuntimeError("token REAL-secret at http://prometheus.real")
            yield {}

        _start_demo(client)
        with patch("src.api.main.stream_agent", boom):
            resp = _ask(client, "/ask/stream")
        assert '"error"' in resp.text
        assert "REAL-secret" not in resp.text
        assert "prometheus.real" not in resp.text
