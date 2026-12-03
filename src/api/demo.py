"""The public demo's sessions and daily caps, kept in the accounts store (docs/demo.md).

A demo session is anonymous: ``POST /auth/demo`` sets the ``sre_demo`` cookie, and its hash lives in
``demo_sessions`` for a day. ``demo_usage`` counts per UTC day: questions per client address, questions in total,
and demo sessions started per address. Rows for earlier days are swept as new ones are written.

The client address is ``CF-Connecting-IP``, which Cloudflare sets. It is trusted only because the web UI's
container is reachable through cloudflared alone (the infra VM's compose file, docs/demo.md). A missing or
unparseable value counts as one shared address, so leaving the header off gains nothing; the daily total bounds
spend whatever any header says.
"""

import contextlib
import ipaddress
import secrets
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fastapi import Request

from src.auth.store import hash_token

DEMO_COOKIE = "sre_demo"
DEMO_SESSION_TTL = timedelta(days=1)
DEMO_SESSIONS_PER_ADDRESS = 20  # demo sessions one address may start in a UTC day
NO_ADDRESS = "unknown"
ADDRESS_HEADER = "cf-connecting-ip"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS demo_sessions (
    token_hash TEXT PRIMARY KEY,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_demo_sessions_expiry ON demo_sessions (expires_at);
CREATE TABLE IF NOT EXISTS demo_usage (
    day TEXT NOT NULL,
    key TEXT NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (day, key)
);
"""


@dataclass(frozen=True)
class DemoVisitor:
    """Someone using the public demo: no account, no history, made-up data only."""

    token_hash: str
    username: str = "demo"


def ensure_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)


def client_address(request: Request) -> str:
    """The visitor's address from ``CF-Connecting-IP``, or one shared bucket when it is missing or not an address."""
    raw = request.headers.get(ADDRESS_HEADER, "").strip()
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return NO_ADDRESS


@contextlib.contextmanager
def _immediate(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _ts(value: datetime) -> str:
    """Fixed-width UTC, so stored times compare as strings."""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _day(now: datetime) -> str:
    return now.astimezone(UTC).date().isoformat()


def _take(conn: sqlite3.Connection, day: str, limits: dict[str, int]) -> bool:
    """Inside a transaction: add one to every key in ``limits`` if none is at its limit; say whether it did."""
    for key, limit in limits.items():
        row = conn.execute("SELECT count FROM demo_usage WHERE day = ? AND key = ?", (day, key)).fetchone()
        if row is not None and row[0] >= limit:
            return False
    for key in limits:
        conn.execute(
            "INSERT INTO demo_usage (day, key, count) VALUES (?, ?, 1) "
            "ON CONFLICT (day, key) DO UPDATE SET count = count + 1",
            (day, key),
        )
    conn.execute("DELETE FROM demo_usage WHERE day < ?", (day,))
    return True


def start_session(conn: sqlite3.Connection, address: str, *, now: datetime) -> str | None:
    """A new demo session token, or None when ``address`` has started its day's share."""
    token = secrets.token_urlsafe(32)
    with _immediate(conn):
        if not _take(conn, _day(now), {f"sessions:{address}": DEMO_SESSIONS_PER_ADDRESS}):
            return None
        conn.execute("DELETE FROM demo_sessions WHERE expires_at <= ?", (_ts(now),))
        conn.execute(
            "INSERT INTO demo_sessions (token_hash, expires_at) VALUES (?, ?)",
            (hash_token(token), _ts(now + DEMO_SESSION_TTL)),
        )
    return token


def find_session(conn: sqlite3.Connection, token: str, *, now: datetime) -> DemoVisitor | None:
    digest = hash_token(token)
    row = conn.execute("SELECT expires_at FROM demo_sessions WHERE token_hash = ?", (digest,)).fetchone()
    if row is None or row[0] <= _ts(now):
        return None
    return DemoVisitor(token_hash=digest)


def end_session(conn: sqlite3.Connection, token: str) -> None:
    conn.execute("DELETE FROM demo_sessions WHERE token_hash = ?", (hash_token(token),))


def take_question(conn: sqlite3.Connection, address: str, *, now: datetime, per_address: int, total: int) -> bool:
    """Count one demo question for ``address`` and the day's total; False (nothing counted) when either is spent."""
    with _immediate(conn):
        return _take(conn, _day(now), {f"questions:{address}": per_address, "questions:*": total})
