"""SQLite store for accounts, login sessions, known login devices and login-failure counters.

Session tokens and device ids are random secrets held by the browser; only their SHA-256 is stored, so a copy of the
database cannot be replayed as a login. Datetimes are fixed-width ISO-8601 UTC strings, as in
``src/incidents/store.py``; naive datetimes are refused.
"""

import hashlib
import os
import re
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

USERNAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,63}")
# A login device not seen for this long is forgotten (the device cookie lives as long).
DEVICE_MAX_AGE = timedelta(days=365)

_SCHEMA_SQL = """\
CREATE TABLE IF NOT EXISTS accounts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    disabled      INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0, 1)),
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash   TEXT PRIMARY KEY,
    account_id   INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    created_at   TEXT NOT NULL,
    refreshed_at TEXT NOT NULL,
    expires_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_account ON sessions(account_id);
CREATE TABLE IF NOT EXISTS login_devices (
    device_hash  TEXT NOT NULL,
    account_id   INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    created_at   TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    PRIMARY KEY (device_hash, account_id)
);
CREATE INDEX IF NOT EXISTS idx_login_devices_seen ON login_devices(last_seen_at);
CREATE TABLE IF NOT EXISTS login_failures (
    key          TEXT PRIMARY KEY,
    count        INTEGER NOT NULL,
    first_at     TEXT NOT NULL,
    locked_until TEXT
);
CREATE INDEX IF NOT EXISTS idx_login_failures_first ON login_failures(first_at);
"""


class AccountExistsError(Exception):
    """An account with that username (any case) already exists."""


class NoSuchAccountError(Exception):
    """No account has that username."""


@dataclass(frozen=True)
class Account:
    id: int
    username: str
    password_hash: str
    disabled: bool
    created_at: datetime


# However often a session is used, it ends this long after sign-in. The sliding window never passes it.
SESSION_MAX_AGE = timedelta(days=90)


@dataclass(frozen=True)
class SessionLookup:
    account: Account
    refreshed: bool  # the expiry moved forward: the caller re-sends the cookie
    expires_at: datetime  # when the session ends, the 90-day cap included


def connect(path: str) -> sqlite3.Connection:
    """Open the store (WAL mode, foreign keys on) and create the schema idempotently.

    The file is made readable by its owner only; SQLite gives the -wal and -shm files the same mode.
    """
    if path != ":memory:":
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        os.chmod(path, 0o600)
    conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(_SCHEMA_SQL)
    return conn


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _to_str(value: datetime) -> str:
    if value.tzinfo is None:
        msg = "naive datetime not allowed; pass a timezone-aware datetime"
        raise ValueError(msg)
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _from_str(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)


@contextmanager
def _immediate(conn: sqlite3.Connection) -> Iterator[None]:
    """One write transaction taken up front, so a read-then-write cannot interleave with another connection's."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _account(row: sqlite3.Row) -> Account:
    return Account(
        id=row["id"],
        username=row["username"],
        password_hash=row["password_hash"],
        disabled=bool(row["disabled"]),
        created_at=_from_str(row["created_at"]),
    )


def validate_username(username: str) -> str:
    """Return ``username`` if it is 1-64 ASCII letters, digits, ``.``, ``_``, ``@`` or ``-``; raise ValueError."""
    if not USERNAME_RE.fullmatch(username):
        msg = (
            "username must be 1-64 characters: ASCII letters, digits, '.', '_', '@' or '-', "
            "starting with a letter or digit"
        )
        raise ValueError(msg)
    return username


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------


def create_account(conn: sqlite3.Connection, username: str, password_hash: str, *, now: datetime) -> Account:
    validate_username(username)
    created = _to_str(now)
    try:
        with _immediate(conn):
            cur = conn.execute(
                "INSERT INTO accounts (username, password_hash, created_at) VALUES (?, ?, ?)",
                (username, password_hash, created),
            )
    except sqlite3.IntegrityError as exc:
        raise AccountExistsError(username) from exc
    row = conn.execute("SELECT * FROM accounts WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _account(row)


def find_account(conn: sqlite3.Connection, username: str) -> Account | None:
    row = conn.execute("SELECT * FROM accounts WHERE username = ?", (username,)).fetchone()
    return _account(row) if row else None


def list_accounts(conn: sqlite3.Connection) -> list[Account]:
    return [_account(r) for r in conn.execute("SELECT * FROM accounts ORDER BY id")]


def _require(conn: sqlite3.Connection, username: str) -> int:
    row = conn.execute("SELECT id FROM accounts WHERE username = ?", (username,)).fetchone()
    if row is None:
        raise NoSuchAccountError(username)
    return int(row["id"])


def set_password(conn: sqlite3.Connection, username: str, password_hash: str) -> None:
    """Change the password and end every session of the account."""
    with _immediate(conn):
        account_id = _require(conn, username)
        conn.execute("UPDATE accounts SET password_hash = ? WHERE id = ?", (password_hash, account_id))
        conn.execute("DELETE FROM sessions WHERE account_id = ?", (account_id,))


def set_password_hash_only(conn: sqlite3.Connection, account_id: int, password_hash: str) -> None:
    """Store a re-hash of the same password (stronger parameters); sessions stay."""
    conn.execute("UPDATE accounts SET password_hash = ? WHERE id = ?", (password_hash, account_id))


def set_disabled(conn: sqlite3.Connection, username: str, *, disabled: bool) -> None:
    """Disable (or re-enable) the account; disabling ends every session."""
    with _immediate(conn):
        account_id = _require(conn, username)
        conn.execute("UPDATE accounts SET disabled = ? WHERE id = ?", (int(disabled), account_id))
        if disabled:
            conn.execute("DELETE FROM sessions WHERE account_id = ?", (account_id,))


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------


def _expiry(created_at: datetime, now: datetime, ttl: timedelta) -> datetime:
    """``ttl`` from ``now``, but never past ``SESSION_MAX_AGE`` from sign-in."""
    return min(now + ttl, created_at + SESSION_MAX_AGE)


def create_session(conn: sqlite3.Connection, account_id: int, *, now: datetime, ttl: timedelta) -> str:
    """Start a session and return its token (the cookie value). Expired sessions are swept first."""
    token = secrets.token_urlsafe(32)
    stamp = _to_str(now)
    with _immediate(conn):
        conn.execute(
            "DELETE FROM sessions WHERE expires_at <= ? OR created_at <= ?",
            (stamp, _to_str(now - SESSION_MAX_AGE)),
        )
        conn.execute(
            "INSERT INTO sessions (token_hash, account_id, created_at, refreshed_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (hash_token(token), account_id, stamp, stamp, _to_str(_expiry(now, now, ttl))),
        )
    return token


def lookup_session(
    conn: sqlite3.Connection, token: str, *, now: datetime, ttl: timedelta, refresh_after: timedelta
) -> SessionLookup | None:
    """The live session's account, or None.

    A session last refreshed ``refresh_after`` ago slides to ``now + ttl``, but never past ``SESSION_MAX_AGE`` from
    its sign-in. The cap reads ``created_at``, so it also ends sessions started before the cap existed.
    """
    token_hash = hash_token(token)
    row = conn.execute(
        "SELECT s.created_at AS session_created_at, s.refreshed_at, s.expires_at, a.* "
        "FROM sessions s JOIN accounts a ON a.id = s.account_id WHERE s.token_hash = ?",
        (token_hash,),
    ).fetchone()
    if row is None:
        return None
    signed_in = _from_str(row["session_created_at"])
    expires_at = min(_from_str(row["expires_at"]), signed_in + SESSION_MAX_AGE)
    if expires_at <= now or row["disabled"]:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
        return None
    refreshed = now - _from_str(row["refreshed_at"]) >= refresh_after
    if refreshed:
        expires_at = _expiry(signed_in, now, ttl)
        conn.execute(
            "UPDATE sessions SET refreshed_at = ?, expires_at = ? WHERE token_hash = ?",
            (_to_str(now), _to_str(expires_at), token_hash),
        )
    return SessionLookup(account=_account(row), refreshed=refreshed, expires_at=expires_at)


def delete_session(conn: sqlite3.Connection, token: str) -> None:
    conn.execute("DELETE FROM sessions WHERE token_hash = ?", (hash_token(token),))


# ---------------------------------------------------------------------------
# Login devices and failure counters (the lockout in src/auth/login.py)
# ---------------------------------------------------------------------------


def remember_device(conn: sqlite3.Connection, device_id: str, account_id: int, *, now: datetime) -> None:
    """Record a successful login from this browser, and forget devices not seen for ``DEVICE_MAX_AGE``."""
    stamp = _to_str(now)
    with _immediate(conn):
        conn.execute("DELETE FROM login_devices WHERE last_seen_at < ?", (_to_str(now - DEVICE_MAX_AGE),))
        conn.execute(
            "INSERT INTO login_devices (device_hash, account_id, created_at, last_seen_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (device_hash, account_id) DO UPDATE SET last_seen_at = excluded.last_seen_at",
            (hash_token(device_id), account_id, stamp, stamp),
        )


def is_known_device(conn: sqlite3.Connection, device_id: str, account_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM login_devices WHERE device_hash = ? AND account_id = ?", (hash_token(device_id), account_id)
    ).fetchone()
    return row is not None


def locked_until(conn: sqlite3.Connection, key: str, *, now: datetime) -> datetime | None:
    """When the lock on ``key`` ends, or None if it is not locked."""
    row = conn.execute("SELECT locked_until FROM login_failures WHERE key = ?", (key,)).fetchone()
    if row is None or row["locked_until"] is None:
        return None
    until = _from_str(row["locked_until"])
    return until if until > now else None


def record_failure(
    conn: sqlite3.Connection, key: str, *, now: datetime, window: timedelta, threshold: int, lock_for: timedelta
) -> datetime | None:
    """Count one failed login against ``key``. Returns the lock's end if this failure locks it, else None.

    Failures count within ``window`` of the first one; an older count starts again at one. Counters past their
    window and not locked are swept first, so made-up usernames cannot grow the table beyond one window's worth.
    """
    stamp = _to_str(now)
    with _immediate(conn):
        conn.execute(
            "DELETE FROM login_failures WHERE first_at < ? AND (locked_until IS NULL OR locked_until <= ?)",
            (_to_str(now - window), stamp),
        )
        row = conn.execute("SELECT count, first_at FROM login_failures WHERE key = ?", (key,)).fetchone()
        if row is None or now - _from_str(row["first_at"]) > window:
            conn.execute(
                "INSERT OR REPLACE INTO login_failures (key, count, first_at, locked_until) VALUES (?, 1, ?, NULL)",
                (key, stamp),
            )
            count = 1
        else:
            count = int(row["count"]) + 1
            conn.execute("UPDATE login_failures SET count = ? WHERE key = ?", (count, key))
        if count < threshold:
            return None
        until = now + lock_for
        # A lock starts a fresh count: the next window begins when the lock ends.
        conn.execute(
            "UPDATE login_failures SET count = 0, first_at = ?, locked_until = ? WHERE key = ?",
            (_to_str(until), _to_str(until), key),
        )
        return until


def clear_failures(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("DELETE FROM login_failures WHERE key = ?", (key,))
