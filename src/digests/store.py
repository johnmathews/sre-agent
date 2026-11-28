"""The image digest's memory: one row, in its own table in the incidents database (``INCIDENT_DB_PATH``).

The row holds the last sent digest (its fingerprint, item count and time) and the time of the last run that
finished without an error, which seeds the last-success gauge after a restart. The table lives in the incidents file
because the digest sends through the incident explainer's Pushover application and that file is already writable
in the container; it is created here, by this module alone, so ``src/incidents/store.py`` is unchanged. Datetimes
are fixed-width ISO-8601 UTC strings, as in the incidents store; naive datetimes are rejected.
"""

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime

_SCHEMA_SQL = """\
CREATE TABLE IF NOT EXISTS image_digest_state (
    id           INTEGER PRIMARY KEY CHECK (id = 1),
    fingerprint  TEXT,
    item_count   INTEGER NOT NULL DEFAULT 0,
    sent_at      TEXT,
    checked_at   TEXT
);
"""


@dataclass(frozen=True)
class DigestState:
    """The last sent digest (``None`` fields before the first one) and the last run without an error."""

    fingerprint: str | None
    sent_at: datetime | None
    item_count: int
    checked_at: datetime | None


def connect(path: str) -> sqlite3.Connection:
    """Open the database (WAL mode, as the incidents store does) and create the digest's table idempotently."""
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_SCHEMA_SQL)
    return conn


def _to_str(value: datetime) -> str:
    if value.tzinfo is None:
        msg = "naive datetime not allowed; pass a timezone-aware datetime"
        raise ValueError(msg)
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _from_str(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value).astimezone(UTC) if value else None


def get_state(conn: sqlite3.Connection) -> DigestState | None:
    """The stored state, or ``None`` before the first run that recorded anything."""
    row = conn.execute("SELECT * FROM image_digest_state WHERE id = 1").fetchone()
    if row is None:
        return None
    return DigestState(
        fingerprint=row["fingerprint"],
        sent_at=_from_str(row["sent_at"]),
        item_count=row["item_count"],
        checked_at=_from_str(row["checked_at"]),
    )


def record_sent(conn: sqlite3.Connection, *, fingerprint: str, item_count: int, now: datetime) -> None:
    """Record a digest Pushover accepted. Call it only after a successful send."""
    at = _to_str(now)
    with conn:
        conn.execute(
            "INSERT INTO image_digest_state (id, fingerprint, item_count, sent_at, checked_at) VALUES (1, ?, ?, ?, ?)"
            " ON CONFLICT(id) DO UPDATE SET fingerprint = excluded.fingerprint, item_count = excluded.item_count,"
            " sent_at = excluded.sent_at, checked_at = excluded.checked_at",
            (fingerprint, item_count, at, at),
        )


def record_checked(conn: sqlite3.Connection, *, now: datetime) -> None:
    """Record a run that finished without an error and sent nothing; the last digest stays as it was."""
    at = _to_str(now)
    with conn:
        conn.execute(
            "INSERT INTO image_digest_state (id, checked_at) VALUES (1, ?)"
            " ON CONFLICT(id) DO UPDATE SET checked_at = excluded.checked_at",
            (at,),
        )


__all__ = ["DigestState", "connect", "get_state", "record_checked", "record_sent"]
