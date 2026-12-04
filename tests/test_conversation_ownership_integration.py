"""Each account sees and continues only its own conversations (/conversations*, /ask, /ask/stream)."""

from collections.abc import AsyncIterator, Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.agent.history import ALL_OWNERS, conversation_owner, get_conversation, save_turn
from src.auth.store import Account

pytestmark = pytest.mark.integration

ALICE = Account(id=1, username="alice", password_hash="", disabled=False, created_at=datetime.now(UTC))
BOB = Account(id=2, username="bob", password_hash="", disabled=False, created_at=datetime.now(UTC))


class Session:
    """Who the test client is signed in as."""

    account: Account = ALICE


@pytest.fixture
def hdir(mock_settings: Any, tmp_path: Path) -> str:
    mock_settings.conversation_history_dir = str(tmp_path)
    for owner, sid, text in (("alice", "alice-1", "alice tank question"), ("bob", "bob-1", "bob tank question")):
        save_turn(str(tmp_path), sid, "user", text, "m", "anthropic", owner=owner)
        save_turn(str(tmp_path), sid, "assistant", "about 60%", "m", "anthropic", owner=owner)
    save_turn(str(tmp_path), "legacy-1", "user", "tank before accounts", "m", "anthropic", owner=ALL_OWNERS)
    return str(tmp_path)


@pytest.fixture
def client(hdir: str) -> Generator[TestClient]:  # noqa: ARG001 - seeds the history
    from src.api.auth import require_account, require_visitor
    from src.api.main import app

    with patch("src.api.main.build_agent", return_value=MagicMock(name="agent")), TestClient(app) as tc:
        app.dependency_overrides[require_account] = lambda: Session.account
        app.dependency_overrides[require_visitor] = lambda: Session.account
        Session.account = ALICE
        yield tc


def _as(account: Account) -> None:
    Session.account = account


class TestConversationRoutes:
    def test_list_and_search_show_only_your_own(self, client: TestClient) -> None:
        assert [c["session_id"] for c in client.get("/conversations").json()] == ["alice-1"]
        assert [r["session_id"] for r in client.get("/conversations/search", params={"q": "tank"}).json()] == [
            "alice-1"
        ]
        _as(BOB)
        assert [c["session_id"] for c in client.get("/conversations").json()] == ["bob-1"]

    def test_another_accounts_conversation_is_404_and_untouched(self, client: TestClient, hdir: str) -> None:
        _as(BOB)
        assert client.get("/conversations/alice-1").status_code == 404
        assert client.patch("/conversations/alice-1", json={"title": "bob's now"}).status_code == 404
        assert client.delete("/conversations/alice-1").status_code == 404
        data = get_conversation(hdir, "alice-1", owner=ALL_OWNERS)
        assert data is not None
        assert data["title"] != "bob's now"

    def test_unclaimed_conversations_are_nobodys(self, client: TestClient) -> None:
        for account in (ALICE, BOB):
            _as(account)
            assert client.get("/conversations/legacy-1").status_code == 404

    def test_your_own_still_works(self, client: TestClient, hdir: str) -> None:
        assert client.get("/conversations/alice-1").json()["turns"][0]["content"] == "alice tank question"
        assert client.patch("/conversations/alice-1", json={"title": "mine"}).json()["title"] == "mine"
        assert client.delete("/conversations/alice-1").status_code == 204
        assert get_conversation(hdir, "alice-1", owner=ALL_OWNERS) is None


class TestAsk:
    @pytest.mark.parametrize("sid", ["bob-1", "legacy-1"])
    def test_ask_refuses_another_accounts_session(self, client: TestClient, sid: str) -> None:
        agent = AsyncMock(return_value="answer")
        with patch("src.api.main.invoke_agent", agent):
            resp = client.post("/ask", json={"question": "continue", "session_id": sid})
        assert resp.status_code == 404
        agent.assert_not_awaited()

    @pytest.mark.parametrize("sid", ["bob-1", "legacy-1"])
    def test_stream_refuses_another_accounts_session(self, client: TestClient, sid: str) -> None:
        stream = MagicMock()
        with patch("src.api.main.stream_agent", stream):
            resp = client.post("/ask/stream", json={"question": "continue", "session_id": sid})
        assert resp.status_code == 404
        stream.assert_not_called()

    def test_ask_runs_the_agent_as_the_signed_in_account(self, client: TestClient) -> None:
        seen: list[str | None] = []

        async def agent(*_: Any, **__: Any) -> str:
            seen.append(conversation_owner.get())
            return "answer"

        with patch("src.api.main.invoke_agent", agent):
            assert client.post("/ask", json={"question": "q", "session_id": "alice-1"}).status_code == 200
            assert client.post("/ask", json={"question": "q"}).status_code == 200  # a new conversation
        assert seen == ["alice", "alice"]
        assert conversation_owner.get() is None

    def test_stream_runs_the_agent_as_the_signed_in_account(self, client: TestClient) -> None:
        seen: list[str | None] = []

        async def stream(*_: Any, **__: Any) -> AsyncIterator[dict[str, str]]:
            seen.append(conversation_owner.get())
            yield {"type": "answer", "content": "done"}

        with patch("src.api.main.stream_agent", stream):
            resp = client.post("/ask/stream", json={"question": "q", "session_id": "alice-1"})
        assert resp.status_code == 200
        assert '"answer"' in resp.text
        assert seen == ["alice"]


class TestHistoryOffTheEventLoop:
    """The list and search routes read every history file, so they run in a worker thread (#41)."""

    @pytest.mark.parametrize(
        ("route", "name"), [("/conversations", "list_conversations"), ("/conversations/search", "search_conversations")]
    )
    def test_full_scans_run_in_a_worker_thread(self, client: TestClient, route: str, name: str) -> None:
        import asyncio

        import src.api.main as main

        real = getattr(main, name)
        loops: list[bool] = []

        def spy(*args: Any, **kwargs: Any) -> Any:
            try:
                asyncio.get_running_loop()
                loops.append(True)
            except RuntimeError:
                loops.append(False)
            return real(*args, **kwargs)

        with patch.object(main, name, side_effect=spy):
            assert client.get(route, params={"q": "tank"}).status_code == 200

        assert loops == [False], "the scan ran on the event loop"


class TestRetentionAtStartup:
    def test_startup_prunes_when_retention_is_set(self, mock_settings: Any, tmp_path: Path) -> None:
        import json

        from src.api.main import app

        hdir = str(tmp_path)
        mock_settings.conversation_history_dir = hdir
        mock_settings.conversation_retention_days = 30
        save_turn(hdir, "ancient", "user", "q", "m", "anthropic", owner="alice")
        save_turn(hdir, "fresh", "user", "q", "m", "anthropic", owner="alice")
        ancient = next(p for p in tmp_path.glob("*_ancient.json"))
        data = json.loads(ancient.read_text())
        data["updated_at"] = "2020-01-01T00:00:00+00:00"
        ancient.write_text(json.dumps(data))

        with patch("src.api.main.build_agent", return_value=MagicMock(name="agent")), TestClient(app):
            pass

        assert not ancient.exists()
        assert any(tmp_path.glob("*_fresh.json"))

    def test_startup_keeps_everything_at_zero(self, mock_settings: Any, tmp_path: Path) -> None:
        import json

        from src.api.main import app

        hdir = str(tmp_path)
        mock_settings.conversation_history_dir = hdir
        mock_settings.conversation_retention_days = 0
        save_turn(hdir, "ancient", "user", "q", "m", "anthropic", owner="alice")
        ancient = next(p for p in tmp_path.glob("*_ancient.json"))
        data = json.loads(ancient.read_text())
        data["updated_at"] = "2020-01-01T00:00:00+00:00"
        ancient.write_text(json.dumps(data))

        with patch("src.api.main.build_agent", return_value=MagicMock(name="agent")), TestClient(app):
            pass

        assert ancient.exists()

    async def test_daily_loop_prunes_again(self, tmp_path: Path) -> None:
        import asyncio
        import json

        import src.api.main as main

        hdir = str(tmp_path)
        save_turn(hdir, "ancient", "user", "q", "m", "anthropic", owner="alice")
        ancient = next(p for p in tmp_path.glob("*_ancient.json"))
        data = json.loads(ancient.read_text())
        data["updated_at"] = "2020-01-01T00:00:00+00:00"
        ancient.write_text(json.dumps(data))

        with patch.object(main, "_RETENTION_INTERVAL_S", 0.01):
            task = asyncio.create_task(main._keep_retention(hdir, 30))
            for _ in range(100):
                await asyncio.sleep(0.01)
                if not ancient.exists():
                    break
            task.cancel()

        assert not ancient.exists()
