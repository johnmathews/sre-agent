"""Unit tests for the image digest's state table in the incidents database."""

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from src.digests import store
from src.incidents import store as incident_store

T0 = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)


def test_empty_store_has_no_state(tmp_path: Path) -> None:
    conn = store.connect(str(tmp_path / "incidents.db"))
    assert store.get_state(conn) is None


def test_record_sent_then_read_back(tmp_path: Path) -> None:
    conn = store.connect(str(tmp_path / "incidents.db"))
    store.record_sent(conn, fingerprint="abc", item_count=3, now=T0)
    state = store.get_state(conn)
    assert state == store.DigestState(fingerprint="abc", sent_at=T0, item_count=3, checked_at=T0)


def test_record_checked_keeps_the_last_digest(tmp_path: Path) -> None:
    conn = store.connect(str(tmp_path / "incidents.db"))
    store.record_sent(conn, fingerprint="abc", item_count=3, now=T0)
    later = T0 + timedelta(days=3)
    store.record_checked(conn, now=later)
    state = store.get_state(conn)
    assert state is not None
    assert (state.fingerprint, state.sent_at, state.checked_at) == ("abc", T0, later)


def test_checked_before_any_digest(tmp_path: Path) -> None:
    conn = store.connect(str(tmp_path / "incidents.db"))
    store.record_checked(conn, now=T0)
    assert store.get_state(conn) == store.DigestState(fingerprint=None, sent_at=None, item_count=0, checked_at=T0)


def test_naive_datetime_rejected(tmp_path: Path) -> None:
    conn = store.connect(str(tmp_path / "incidents.db"))
    with pytest.raises(ValueError, match="naive"):
        store.record_checked(conn, now=datetime(2026, 11, 30, 9, 0))  # noqa: DTZ001


def test_shares_the_incidents_file_with_the_incident_store(tmp_path: Path) -> None:
    path = str(tmp_path / "incidents.db")
    incident_store.connect(path).close()
    conn = store.connect(path)
    store.record_sent(conn, fingerprint="abc", item_count=1, now=T0)
    conn.close()
    tables = {r[0] for r in sqlite3.connect(path).execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"incidents", "image_digest_state"} <= tables
    again = incident_store.connect(path)  # the incident store still opens it
    assert incident_store.list_unfinished(again) == []
