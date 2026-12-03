"""The accounts CLI: python -m src.auth."""

import io
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import argon2
import pytest

from src.auth import __main__ as cli
from src.auth import store

PW = "a long enough password"


def _answers(*values: str) -> Callable[[str], str]:
    it: Iterator[str] = iter(values)
    return lambda _prompt: next(it)


@pytest.fixture
def db(tmp_path: Path) -> str:
    return str(tmp_path / "auth.db")


def _run(db: str, *argv: str, answers: tuple[str, ...] = (PW, PW)) -> int:
    return cli.main(["--db", db, *argv], read=_answers(*answers))


def test_add_then_list(db: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert _run(db, "add", "owner") == 0
    account = store.find_account(store.connect(db), "owner")
    assert account is not None
    assert argon2.PasswordHasher().verify(account.password_hash, PW)
    assert _run(db, "list") == 0
    assert "owner\tactive" in capsys.readouterr().out


def test_add_reads_stdin(db: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(PW + "\n"))
    assert cli.main(["--db", db, "add", "owner", "--password-stdin"]) == 0
    account = store.find_account(store.connect(db), "owner")
    assert account is not None
    assert argon2.PasswordHasher().verify(account.password_hash, PW)


@pytest.mark.parametrize(
    ("answers", "message"),
    [((PW, PW + "x"), "differ"), (("short", "short"), "at least 12")],
)
def test_bad_passwords_are_refused(
    db: str, answers: tuple[str, ...], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(db, "add", "owner", answers=answers) == 1
    assert message in capsys.readouterr().err
    assert store.find_account(store.connect(db), "owner") is None


def test_duplicate_and_bad_username(db: str, capsys: pytest.CaptureFixture[str]) -> None:
    _run(db, "add", "owner")
    assert _run(db, "add", "OWNER") == 1
    assert _run(db, "add", "bad name") == 1
    err = capsys.readouterr().err
    assert "already exists" in err
    assert "username must be" in err


def test_passwd_disable_enable(db: str) -> None:
    _run(db, "add", "owner")
    conn = store.connect(db)
    account = store.find_account(conn, "owner")
    assert account is not None
    token = store.create_session(conn, account.id, now=datetime.now(UTC), ttl=timedelta(days=1))
    assert _run(db, "passwd", "owner", answers=("another long password",) * 2) == 0
    assert (
        store.lookup_session(conn, token, now=datetime.now(UTC), ttl=timedelta(days=1), refresh_after=timedelta(days=1))
        is None
    )
    assert _run(db, "disable", "owner") == 0
    assert store.find_account(conn, "owner").disabled  # type: ignore[union-attr]
    assert _run(db, "enable", "owner") == 0
    assert not store.find_account(conn, "owner").disabled  # type: ignore[union-attr]


def test_unknown_account(db: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert _run(db, "disable", "ghost") == 1
    assert "no account ghost" in capsys.readouterr().err


def test_claim_conversations_gives_unowned_ones_to_an_account(
    db: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from src.agent.history import ALL_OWNERS, get_conversation, save_turn

    hdir = tmp_path / "conversations"
    save_turn(str(hdir), "old1", "user", "q", "m", "anthropic", owner=ALL_OWNERS)
    save_turn(str(hdir), "mine", "user", "q", "m", "anthropic", owner="friend")
    _run(db, "add", "Owner")

    assert _run(db, "claim-conversations", "owner", "--history-dir", str(hdir)) == 0
    assert "1 conversation(s) without an owner now belong to Owner" in capsys.readouterr().out
    old = get_conversation(str(hdir), "old1", owner=ALL_OWNERS)
    assert old is not None
    assert old["owner"] == "Owner"  # the account's own spelling
    mine = get_conversation(str(hdir), "mine", owner=ALL_OWNERS)
    assert mine is not None
    assert mine["owner"] == "friend"


def test_claim_conversations_needs_an_existing_account(
    db: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(db, "claim-conversations", "ghost", "--history-dir", str(tmp_path)) == 1
    assert "no account ghost" in capsys.readouterr().err


def test_no_store_configured(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("AUTH_DB_PATH", raising=False)
    assert cli.main(["--db", "", "list"]) == 2
    assert "AUTH_DB_PATH" in capsys.readouterr().err
