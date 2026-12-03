"""Conversation ownership in the history store: each file names the account that owns it."""

import glob
import json
import os
from pathlib import Path
from typing import Any

import pytest

from src.agent.history import (
    assign_unowned,
    conversation_owner,
    delete_conversation,
    get_conversation,
    list_conversations,
    load_turns,
    owned_by,
    owner_conflict,
    rename_conversation,
    save_turn,
    search_conversations,
)


def _save(history_dir: str, session_id: str, content: str = "disk usage on tank", owner: str | None = None) -> None:
    save_turn(history_dir, session_id, "user", content, "m", "anthropic", owner=owner)
    save_turn(history_dir, session_id, "assistant", "about 60%", "m", "anthropic", owner=owner)


def _file(history_dir: str, session_id: str) -> dict[str, Any]:
    (path,) = glob.glob(os.path.join(history_dir, f"*_{session_id}.json"))
    with open(path) as f:
        data: dict[str, Any] = json.load(f)
    return data


@pytest.fixture
def hdir(tmp_path: Path) -> str:
    return str(tmp_path)


class TestSaving:
    def test_a_new_conversation_records_its_owner(self, hdir: str) -> None:
        _save(hdir, "s1", owner="alice")
        assert _file(hdir, "s1")["owner"] == "alice"

    def test_the_owner_survives_later_writes_without_one(self, hdir: str) -> None:
        _save(hdir, "s1", owner="alice")
        save_turn(hdir, "s1", "user", "again", "m", "anthropic")
        data = _file(hdir, "s1")
        assert data["owner"] == "alice"
        assert data["turn_count"] == 2

    def test_another_account_cannot_append(self, hdir: str) -> None:
        _save(hdir, "s1", owner="alice")
        save_turn(hdir, "s1", "user", "hijack", "m", "anthropic", owner="bob")
        data = _file(hdir, "s1")
        assert data["owner"] == "alice"
        assert all(t["content"] != "hijack" for t in data["turns"])

    def test_owner_is_matched_without_regard_to_case(self, hdir: str) -> None:
        _save(hdir, "s1", owner="Alice")
        save_turn(hdir, "s1", "user", "more", "m", "anthropic", owner="alice")
        assert _file(hdir, "s1")["turn_count"] == 2

    def test_owned_by_sets_the_owner_for_the_agent_code(self, hdir: str) -> None:
        assert conversation_owner.get() is None
        with owned_by("alice"):
            _save(hdir, "s1")  # the agent calls save_turn without an owner
            assert conversation_owner.get() == "alice"
        assert conversation_owner.get() is None
        assert _file(hdir, "s1")["owner"] == "alice"

    def test_rename_keeps_the_owner(self, hdir: str) -> None:
        _save(hdir, "s1", owner="alice")
        assert rename_conversation(hdir, "s1", "new name", owner="alice")
        assert _file(hdir, "s1")["owner"] == "alice"


class TestReading:
    @pytest.fixture(autouse=True)
    def _seed(self, hdir: str) -> None:
        _save(hdir, "a1", "alice asks about tank", owner="alice")
        _save(hdir, "b1", "bob asks about tank", owner="bob")
        _save(hdir, "old", "tank, from before accounts")  # no owner

    def test_list_shows_only_the_owners(self, hdir: str) -> None:
        assert [c["session_id"] for c in list_conversations(hdir, owner="alice")] == ["a1"]
        assert {c["session_id"] for c in list_conversations(hdir, owner="ALICE")} == {"a1"}
        assert {c["session_id"] for c in list_conversations(hdir)} == {"a1", "b1", "old"}  # no filter: /mcp, CLI

    def test_search_shows_only_the_owners(self, hdir: str) -> None:
        assert [r["session_id"] for r in search_conversations(hdir, "tank", owner="bob")] == ["b1"]
        assert len(search_conversations(hdir, "tank")) == 3

    def test_get_rename_delete_refuse_other_accounts(self, hdir: str) -> None:
        assert get_conversation(hdir, "a1", owner="bob") is None
        assert get_conversation(hdir, "old", owner="bob") is None
        assert not rename_conversation(hdir, "a1", "mine now", owner="bob")
        assert not delete_conversation(hdir, "a1", owner="bob")
        data = get_conversation(hdir, "a1", owner="alice")
        assert data is not None
        assert data["title"] != "mine now"
        assert delete_conversation(hdir, "a1", owner="alice")

    def test_load_turns_gives_nothing_from_another_accounts_file(self, hdir: str) -> None:
        with owned_by("bob"):
            assert load_turns(hdir, "a1") == []
            assert load_turns(hdir, "old") == []
            assert len(load_turns(hdir, "b1")) == 2
        assert len(load_turns(hdir, "a1")) == 2  # no owner in context: CLI, eval

    def test_owner_conflict(self, hdir: str) -> None:
        assert owner_conflict(hdir, "a1", "bob")
        assert owner_conflict(hdir, "old", "bob")  # unowned is nobody's until claimed
        assert not owner_conflict(hdir, "a1", "alice")
        assert not owner_conflict(hdir, "brand-new", "bob")


def test_assign_unowned_claims_only_files_without_an_owner(hdir: str) -> None:
    _save(hdir, "a1", owner="alice")
    _save(hdir, "old1")
    _save(hdir, "old2")
    assert assign_unowned(hdir, "owner") == 2
    assert _file(hdir, "old1")["owner"] == "owner"
    assert _file(hdir, "a1")["owner"] == "alice"
    assert assign_unowned(hdir, "owner") == 0
