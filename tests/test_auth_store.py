"""The accounts store: accounts, sessions, known login devices and failure counters (SQLite in a temp file)."""

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from src.auth import store

T0 = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
TTL = timedelta(days=30)
REFRESH_AFTER = timedelta(days=1)


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    return store.connect(str(tmp_path / "auth.db"))


class TestAccounts:
    def test_create_and_find_ignores_case(self, conn: sqlite3.Connection) -> None:
        account = store.create_account(conn, "Owner", "hash-1", now=T0)
        found = store.find_account(conn, "owner")
        assert found == account
        assert found is not None
        assert found.username == "Owner"
        assert found.password_hash == "hash-1"
        assert not found.disabled

    def test_duplicate_username_refused(self, conn: sqlite3.Connection) -> None:
        store.create_account(conn, "owner", "h", now=T0)
        with pytest.raises(store.AccountExistsError):
            store.create_account(conn, "OWNER", "h", now=T0)

    @pytest.mark.parametrize("name", ["", " owner", "a" * 65, "own er", "ówner", "owner\n"])
    def test_bad_username_refused(self, conn: sqlite3.Connection, name: str) -> None:
        with pytest.raises(ValueError, match="username"):
            store.create_account(conn, name, "h", now=T0)

    def test_set_password_ends_every_session(self, conn: sqlite3.Connection) -> None:
        account = store.create_account(conn, "owner", "old", now=T0)
        token = store.create_session(conn, account.id, now=T0, ttl=TTL)
        store.set_password(conn, "owner", "new")
        assert store.find_account(conn, "owner").password_hash == "new"  # type: ignore[union-attr]
        assert store.lookup_session(conn, token, now=T0, ttl=TTL, refresh_after=REFRESH_AFTER) is None

    def test_disable_ends_every_session_and_hides_from_lookup(self, conn: sqlite3.Connection) -> None:
        account = store.create_account(conn, "owner", "h", now=T0)
        token = store.create_session(conn, account.id, now=T0, ttl=TTL)
        store.set_disabled(conn, "owner", disabled=True)
        assert store.find_account(conn, "owner").disabled  # type: ignore[union-attr]
        assert store.lookup_session(conn, token, now=T0, ttl=TTL, refresh_after=REFRESH_AFTER) is None

    def test_unknown_username_raises_on_change(self, conn: sqlite3.Connection) -> None:
        with pytest.raises(store.NoSuchAccountError):
            store.set_password(conn, "nobody", "h")
        with pytest.raises(store.NoSuchAccountError):
            store.set_disabled(conn, "nobody", disabled=True)

    def test_list_accounts_in_creation_order(self, conn: sqlite3.Connection) -> None:
        store.create_account(conn, "b", "h", now=T0)
        store.create_account(conn, "a", "h", now=T0 + timedelta(seconds=1))
        assert [a.username for a in store.list_accounts(conn)] == ["b", "a"]


def test_the_store_file_is_private(tmp_path: Path) -> None:
    path = tmp_path / "auth.db"
    conn = store.connect(str(path))
    store.create_account(conn, "owner", "h", now=T0)
    assert path.stat().st_mode & 0o777 == 0o600
    wal = tmp_path / "auth.db-wal"
    assert wal.exists()
    assert wal.stat().st_mode & 0o777 == 0o600


class TestSessions:
    def test_token_is_stored_hashed(self, conn: sqlite3.Connection) -> None:
        account = store.create_account(conn, "owner", "h", now=T0)
        token = store.create_session(conn, account.id, now=T0, ttl=TTL)
        assert len(token) >= 40
        stored = [row[0] for row in conn.execute("SELECT token_hash FROM sessions")]
        assert stored == [store.hash_token(token)]
        assert token not in stored

    def test_lookup_returns_account(self, conn: sqlite3.Connection) -> None:
        account = store.create_account(conn, "owner", "h", now=T0)
        token = store.create_session(conn, account.id, now=T0, ttl=TTL)
        found = store.lookup_session(conn, token, now=T0 + timedelta(hours=1), ttl=TTL, refresh_after=REFRESH_AFTER)
        assert found is not None
        assert found.account == account
        assert not found.refreshed

    def test_unknown_token(self, conn: sqlite3.Connection) -> None:
        assert store.lookup_session(conn, "nope", now=T0, ttl=TTL, refresh_after=REFRESH_AFTER) is None

    def test_expired_session_is_gone(self, conn: sqlite3.Connection) -> None:
        account = store.create_account(conn, "owner", "h", now=T0)
        token = store.create_session(conn, account.id, now=T0, ttl=TTL)
        later = T0 + TTL + timedelta(seconds=1)
        assert store.lookup_session(conn, token, now=later, ttl=TTL, refresh_after=REFRESH_AFTER) is None
        assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0

    def test_sliding_refresh_after_a_day(self, conn: sqlite3.Connection) -> None:
        account = store.create_account(conn, "owner", "h", now=T0)
        token = store.create_session(conn, account.id, now=T0, ttl=TTL)
        day2 = T0 + timedelta(days=1, minutes=1)
        found = store.lookup_session(conn, token, now=day2, ttl=TTL, refresh_after=REFRESH_AFTER)
        assert found is not None
        assert found.refreshed
        # 30 days after the refresh, not after creation, it still holds.
        later = T0 + TTL + timedelta(days=1)
        assert store.lookup_session(conn, token, now=later, ttl=TTL, refresh_after=REFRESH_AFTER) is not None

    def test_sliding_never_passes_ninety_days_from_sign_in(self, conn: sqlite3.Connection) -> None:
        account = store.create_account(conn, "owner", "h", now=T0)
        token = store.create_session(conn, account.id, now=T0, ttl=TTL)
        for day in (20, 40, 60, 80):  # used every 20 days: the 30-day window alone would never end
            found = store.lookup_session(
                conn, token, now=T0 + timedelta(days=day), ttl=TTL, refresh_after=REFRESH_AFTER
            )
            assert found is not None and found.refreshed
        assert found.expires_at == T0 + store.SESSION_MAX_AGE  # day 80 + 30 is past the cap: clamped to it
        just_before = T0 + store.SESSION_MAX_AGE - timedelta(seconds=1)
        assert store.lookup_session(conn, token, now=just_before, ttl=TTL, refresh_after=REFRESH_AFTER) is not None
        at_cap = T0 + store.SESSION_MAX_AGE
        assert store.lookup_session(conn, token, now=at_cap, ttl=TTL, refresh_after=REFRESH_AFTER) is None
        assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0

    def test_a_ttl_longer_than_the_cap_stops_at_the_cap(self, conn: sqlite3.Connection) -> None:
        account = store.create_account(conn, "owner", "h", now=T0)
        token = store.create_session(conn, account.id, now=T0, ttl=timedelta(days=365))
        found = store.lookup_session(conn, token, now=T0, ttl=timedelta(days=365), refresh_after=REFRESH_AFTER)
        assert found is not None
        assert found.expires_at == T0 + store.SESSION_MAX_AGE

    def test_a_session_from_before_the_cap_counts_from_its_sign_in(self, conn: sqlite3.Connection) -> None:
        # A session written before the cap existed: signed in 91 days ago, refreshed an hour ago, so its own
        # expires_at is still weeks away. The cap reads created_at, which every session row has.
        account = store.create_account(conn, "owner", "h", now=T0)
        token = store.create_session(conn, account.id, now=T0, ttl=TTL)
        now = T0 + timedelta(days=91)
        conn.execute(
            "UPDATE sessions SET refreshed_at = ?, expires_at = ?",
            ((now - timedelta(hours=1)).isoformat(), (now + timedelta(days=29)).isoformat()),
        )
        assert store.lookup_session(conn, token, now=now, ttl=TTL, refresh_after=REFRESH_AFTER) is None

    def test_delete_session(self, conn: sqlite3.Connection) -> None:
        account = store.create_account(conn, "owner", "h", now=T0)
        token = store.create_session(conn, account.id, now=T0, ttl=TTL)
        store.delete_session(conn, token)
        assert store.lookup_session(conn, token, now=T0, ttl=TTL, refresh_after=REFRESH_AFTER) is None

    def test_create_session_sweeps_expired_rows(self, conn: sqlite3.Connection) -> None:
        account = store.create_account(conn, "owner", "h", now=T0)
        store.create_session(conn, account.id, now=T0, ttl=TTL)
        store.create_session(conn, account.id, now=T0 + TTL + timedelta(days=1), ttl=TTL)
        assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1


class TestDevices:
    def test_remember_and_know(self, conn: sqlite3.Connection) -> None:
        account = store.create_account(conn, "owner", "h", now=T0)
        assert not store.is_known_device(conn, "dev-1", account.id)
        store.remember_device(conn, "dev-1", account.id, now=T0)
        store.remember_device(conn, "dev-1", account.id, now=T0)  # idempotent
        assert store.is_known_device(conn, "dev-1", account.id)
        other = store.create_account(conn, "friend", "h", now=T0)
        assert not store.is_known_device(conn, "dev-1", other.id)

    def test_devices_not_seen_for_a_year_are_swept(self, conn: sqlite3.Connection) -> None:
        account = store.create_account(conn, "owner", "h", now=T0)
        store.remember_device(conn, "dev-1", account.id, now=T0)
        store.remember_device(conn, "dev-2", account.id, now=T0 + timedelta(days=200))
        store.remember_device(conn, "dev-1", account.id, now=T0 + timedelta(days=300))  # seen again
        store.remember_device(conn, "dev-3", account.id, now=T0 + timedelta(days=600))
        assert store.is_known_device(conn, "dev-1", account.id)  # last seen 300 days before
        assert not store.is_known_device(conn, "dev-2", account.id)  # last seen 400 days before
        assert store.is_known_device(conn, "dev-3", account.id)

    def test_device_id_is_stored_hashed(self, conn: sqlite3.Connection) -> None:
        account = store.create_account(conn, "owner", "h", now=T0)
        store.remember_device(conn, "dev-1", account.id, now=T0)
        assert [r[0] for r in conn.execute("SELECT device_hash FROM login_devices")] == [store.hash_token("dev-1")]


class TestFailures:
    WINDOW = timedelta(minutes=15)

    def _fail(self, conn: sqlite3.Connection, key: str, at: datetime) -> datetime | None:
        return store.record_failure(conn, key, now=at, window=self.WINDOW, threshold=5, lock_for=self.WINDOW)

    def test_locks_on_the_fifth_failure_in_the_window(self, conn: sqlite3.Connection) -> None:
        for i in range(4):
            assert self._fail(conn, "k", T0 + timedelta(minutes=i)) is None
        until = self._fail(conn, "k", T0 + timedelta(minutes=4))
        assert until == T0 + timedelta(minutes=4) + self.WINDOW
        assert store.locked_until(conn, "k", now=T0 + timedelta(minutes=5)) == until
        assert store.locked_until(conn, "k", now=until) is None

    def test_failures_outside_the_window_start_a_new_count(self, conn: sqlite3.Connection) -> None:
        for i in range(4):
            self._fail(conn, "k", T0 + timedelta(minutes=i))
        assert self._fail(conn, "k", T0 + timedelta(minutes=30)) is None
        assert store.locked_until(conn, "k", now=T0 + timedelta(minutes=30)) is None

    def test_keys_are_independent_and_clear_resets(self, conn: sqlite3.Connection) -> None:
        for i in range(5):
            self._fail(conn, "a", T0 + timedelta(seconds=i))
        assert store.locked_until(conn, "b", now=T0) is None
        store.clear_failures(conn, "a")
        assert store.locked_until(conn, "a", now=T0 + timedelta(seconds=10)) is None

    def test_spent_counters_are_swept(self, conn: sqlite3.Connection) -> None:
        for name in ("a", "b", "c"):
            self._fail(conn, name, T0)
        for i in range(5):  # "k" locks until T0 + 19 min
            self._fail(conn, "k", T0 + timedelta(minutes=i))
        self._fail(conn, "d", T0 + timedelta(minutes=17))
        keys = {r[0] for r in conn.execute("SELECT key FROM login_failures")}
        assert keys == {"k", "d"}  # a, b, c are past their window; k is still locked
        self._fail(conn, "e", T0 + timedelta(minutes=50))
        keys = {r[0] for r in conn.execute("SELECT key FROM login_failures")}
        assert keys == {"e"}

    def test_naive_datetime_refused(self, conn: sqlite3.Connection) -> None:
        with pytest.raises(ValueError, match="naive"):
            store.create_account(conn, "owner", "h", now=datetime(2026, 12, 3))  # noqa: DTZ001
