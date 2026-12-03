"""Login: password check, per-browser lockout, sessions, the hasher queue."""

import asyncio
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import argon2
import pytest

from src.auth import store
from src.auth.login import Busy, Hasher, Invalid, Locked, LoginPolicy, Success, login

T0 = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
POLICY = LoginPolicy(
    session_ttl=timedelta(days=30),
    threshold=5,
    window=timedelta(minutes=15),
    lock_for=timedelta(minutes=15),
)


@pytest.fixture
def hasher() -> Hasher:
    return Hasher(argon2.PasswordHasher(time_cost=1, memory_cost=8, parallelism=1), max_waiting=2, wait_seconds=1.0)


@pytest.fixture
def conn(tmp_path: Path, hasher: Hasher) -> sqlite3.Connection:
    c = store.connect(str(tmp_path / "auth.db"))
    store.create_account(c, "owner", hasher.hash_sync("right horse"), now=T0)
    return c


async def _login(
    conn: sqlite3.Connection, hasher: Hasher, password: str, device: str | None, at: datetime, user: str = "owner"
) -> Success | Invalid | Locked | Busy:
    return await login(conn, hasher, user, password, device_id=device, now=at, policy=POLICY)


async def test_right_password_starts_a_session_and_mints_a_device(conn: sqlite3.Connection, hasher: Hasher) -> None:
    result = await _login(conn, hasher, "right horse", None, T0)
    assert isinstance(result, Success)
    assert result.account.username == "owner"
    found = store.lookup_session(conn, result.token, now=T0, ttl=POLICY.session_ttl, refresh_after=timedelta(days=1))
    assert found is not None
    assert result.device_id
    assert store.is_known_device(conn, result.device_id, result.account.id)


async def test_existing_device_cookie_is_kept(conn: sqlite3.Connection, hasher: Hasher) -> None:
    result = await _login(conn, hasher, "right horse", "my-browser", T0)
    assert isinstance(result, Success)
    assert result.device_id == "my-browser"


async def test_wrong_password_and_unknown_user_look_the_same(conn: sqlite3.Connection, hasher: Hasher) -> None:
    assert isinstance(await _login(conn, hasher, "wrong", None, T0), Invalid)
    assert isinstance(await _login(conn, hasher, "x", None, T0, user="nobody"), Invalid)


@pytest.mark.parametrize("name", ["", "x" * 65, "bad name", "owner\n", "ünïcode", "-leading", "a/b"])
async def test_malformed_usernames_are_refused_before_any_write(
    conn: sqlite3.Connection, hasher: Hasher, name: str
) -> None:
    for i in range(6):
        assert isinstance(await _login(conn, hasher, "guess", None, T0 + timedelta(seconds=i), user=name), Invalid)
    assert conn.execute("SELECT COUNT(*) FROM login_failures").fetchone()[0] == 0


async def test_disabled_account_cannot_log_in(conn: sqlite3.Connection, hasher: Hasher) -> None:
    store.set_disabled(conn, "owner", disabled=True)
    assert isinstance(await _login(conn, hasher, "right horse", None, T0), Invalid)


async def test_five_failures_from_unknown_clients_lock_new_browsers(conn: sqlite3.Connection, hasher: Hasher) -> None:
    results = [await _login(conn, hasher, "guess", None, T0 + timedelta(seconds=i)) for i in range(5)]
    assert all(isinstance(r, Invalid) for r in results[:4])
    assert isinstance(results[4], Locked)
    # Even the right password from a new browser waits out the lock: the documented cost of this design.
    locked = await _login(conn, hasher, "right horse", None, T0 + timedelta(minutes=1))
    assert isinstance(locked, Locked)
    assert locked.retry_after_seconds == 14 * 60 + 4
    after = await _login(conn, hasher, "right horse", None, T0 + timedelta(minutes=16))
    assert isinstance(after, Success)


async def test_a_stranger_cannot_lock_the_owner_out_of_a_known_browser(
    conn: sqlite3.Connection, hasher: Hasher
) -> None:
    first = await _login(conn, hasher, "right horse", None, T0)
    assert isinstance(first, Success)
    owners_browser = first.device_id
    for i in range(10):
        await _login(conn, hasher, "guess", None, T0 + timedelta(minutes=1, seconds=i))
    assert isinstance(await _login(conn, hasher, "right horse", None, T0 + timedelta(minutes=2)), Locked)
    again = await _login(conn, hasher, "right horse", owners_browser, T0 + timedelta(minutes=2))
    assert isinstance(again, Success)


async def test_a_known_browser_locks_only_itself(conn: sqlite3.Connection, hasher: Hasher) -> None:
    first = await _login(conn, hasher, "right horse", None, T0)
    assert isinstance(first, Success)
    browser = first.device_id
    results = [await _login(conn, hasher, "typo", browser, T0 + timedelta(seconds=i)) for i in range(5)]
    assert isinstance(results[4], Locked)
    assert isinstance(await _login(conn, hasher, "right horse", browser, T0 + timedelta(minutes=1)), Locked)
    # Other clients use the shared counter, which this browser's typos did not touch.
    assert isinstance(await _login(conn, hasher, "right horse", None, T0 + timedelta(minutes=1)), Success)


async def test_success_clears_the_counter(conn: sqlite3.Connection, hasher: Hasher) -> None:
    for i in range(4):
        await _login(conn, hasher, "guess", None, T0 + timedelta(seconds=i))
    assert isinstance(await _login(conn, hasher, "right horse", None, T0 + timedelta(seconds=5)), Success)
    for i in range(4):
        assert isinstance(await _login(conn, hasher, "guess", None, T0 + timedelta(seconds=10 + i)), Invalid)


async def test_unknown_usernames_lock_too(conn: sqlite3.Connection, hasher: Hasher) -> None:
    results = [await _login(conn, hasher, "x", None, T0 + timedelta(seconds=i), user="ghost") for i in range(5)]
    assert isinstance(results[4], Locked)


async def test_outdated_hash_is_upgraded_on_login(tmp_path: Path) -> None:
    old = argon2.PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
    new = Hasher(argon2.PasswordHasher(time_cost=2, memory_cost=16, parallelism=1), max_waiting=2, wait_seconds=1.0)
    conn = store.connect(str(tmp_path / "a.db"))
    store.create_account(conn, "owner", old.hash("pw"), now=T0)
    assert isinstance(await login(conn, new, "owner", "pw", device_id=None, now=T0, policy=POLICY), Success)
    stored = store.find_account(conn, "owner")
    assert stored is not None
    assert not new.needs_rehash(stored.password_hash)


async def test_hasher_refuses_when_the_queue_is_full() -> None:
    gate = threading.Event()

    class SlowHasher(Hasher):
        def _verify_blocking(self, password_hash: str, password: str) -> bool:
            gate.wait(timeout=5)
            return False

    ph = argon2.PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
    h = SlowHasher(ph, max_waiting=1, wait_seconds=0.2)
    digest = ph.hash("x")
    running = asyncio.create_task(h.verify(digest, "x"))  # holds the slot
    await asyncio.sleep(0.05)
    waiting = asyncio.create_task(h.verify(digest, "x"))  # the one place in the queue
    await asyncio.sleep(0.05)
    from src.auth.login import HasherBusyError

    with pytest.raises(HasherBusyError):
        await h.verify(digest, "x")  # no place left
    with pytest.raises(HasherBusyError):
        await waiting  # waited longer than wait_seconds
    gate.set()
    assert await running is False


async def test_busy_hasher_gives_busy_result(conn: sqlite3.Connection) -> None:
    class Full(Hasher):
        async def verify(self, password_hash: str, password: str) -> bool:
            from src.auth.login import HasherBusyError

            raise HasherBusyError

    full = Full(argon2.PasswordHasher(time_cost=1, memory_cost=8, parallelism=1), max_waiting=1, wait_seconds=0.1)
    result = await login(conn, full, "owner", "right horse", device_id=None, now=T0, policy=POLICY)
    assert isinstance(result, Busy)
