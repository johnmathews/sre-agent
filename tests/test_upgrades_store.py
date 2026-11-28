"""Tests for the Upgrade Advisor SQLite store."""

import logging
import sqlite3
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.upgrades import store

T0 = datetime(2026, 10, 26, 6, 0, tzinfo=UTC)


@pytest.fixture
def conn() -> sqlite3.Connection:
    return store.connect(":memory:")


def _verdict(conn: sqlite3.Connection, container: str = "prometheus", digest: str = "sha256:new") -> int:
    return store.save_verdict(
        conn,
        container=container,
        running_digest="sha256:old",
        candidate_digest=digest,
        running_version="v3.1.0",
        candidate_version="v3.1.1",
        verdict="upgrade",
        summary="patch release",
        details={"risks": ["none"], "n": 1},
        now=T0,
    )


def test_connect_is_idempotent_and_enables_wal(tmp_path: Path) -> None:
    path = str(tmp_path / "u.db")
    store.connect(path).close()
    c = store.connect(path)
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_first_seen_is_sticky(conn: sqlite3.Connection) -> None:
    first = store.first_seen(conn, "prometheus", "sha256:a", T0)
    again = store.first_seen(conn, "prometheus", "sha256:a", T0 + timedelta(days=5))
    assert first == T0
    assert again == T0
    assert store.first_seen(conn, "prometheus", "sha256:b", T0 + timedelta(days=5)) == T0 + timedelta(days=5)


def test_naive_datetime_rejected(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="naive"):
        store.first_seen(conn, "c", "d", datetime(2026, 1, 1))  # noqa: DTZ001


def test_batch_token_is_single_use(conn: sqlite3.Connection) -> None:
    bid, token = store.create_batch(conn, [_verdict(conn)], T0, timedelta(hours=48))
    assert store.consume_batch(conn, bid, token, T0 + timedelta(hours=1)) == "ok"
    assert store.consume_batch(conn, bid, token, T0 + timedelta(hours=2)) == "used"
    batch = store.get_batch(conn, bid)
    assert batch is not None
    assert batch.used_at == T0 + timedelta(hours=1)


def test_create_batch_generates_and_returns_token(conn: sqlite3.Connection) -> None:
    _, t1 = store.create_batch(conn, [_verdict(conn, "a")], T0, timedelta(hours=1))
    _, t2 = store.create_batch(conn, [_verdict(conn, "b")], T0, timedelta(hours=1))
    assert len(t1) >= 43
    assert t1 != t2


def test_batch_token_expires_after_ttl(conn: sqlite3.Connection) -> None:
    bid, token = store.create_batch(conn, [_verdict(conn)], T0, timedelta(hours=48))
    assert store.consume_batch(conn, bid, token, T0 + timedelta(hours=49)) == "expired"
    batch = store.get_batch(conn, bid)
    assert batch is not None
    assert batch.used_at is None


def test_expiry_boundary_is_expired(conn: sqlite3.Connection) -> None:
    bid, token = store.create_batch(conn, [_verdict(conn)], T0, timedelta(hours=48))
    expires = T0 + timedelta(hours=48)
    assert store.check_batch(conn, bid, token, expires - timedelta(microseconds=1)) == "ok"
    assert store.consume_batch(conn, bid, token, expires) == "expired"
    assert store.consume_batch(conn, bid, token, expires - timedelta(microseconds=1)) == "ok"


def test_used_beats_expired(conn: sqlite3.Connection) -> None:
    bid, token = store.create_batch(conn, [_verdict(conn)], T0, timedelta(hours=48))
    assert store.consume_batch(conn, bid, token, T0) == "ok"
    late = T0 + timedelta(days=30)
    assert store.consume_batch(conn, bid, token, late) == "used"
    assert store.check_batch(conn, bid, token, late) == "used"


def test_wrong_token_is_invalid(conn: sqlite3.Connection) -> None:
    bid, token = store.create_batch(conn, [_verdict(conn)], T0, timedelta(hours=48))
    assert store.consume_batch(conn, bid, "nope", T0) == "invalid"
    assert store.consume_batch(conn, "unknown", token, T0) == "invalid"
    batch = store.get_batch(conn, bid)
    assert batch is not None
    assert batch.used_at is None
    assert store.consume_batch(conn, bid, token, T0) == "ok"


def test_check_batch_reports_all_states_without_writing(conn: sqlite3.Connection) -> None:
    bid, token = store.create_batch(conn, [_verdict(conn)], T0, timedelta(hours=48))
    assert store.check_batch(conn, bid, token, T0) == "ok"
    assert store.check_batch(conn, bid, "nope", T0) == "invalid"
    assert store.check_batch(conn, "unknown", token, T0) == "invalid"
    assert store.check_batch(conn, bid, token, T0 + timedelta(hours=49)) == "expired"
    batch = store.get_batch(conn, bid)
    assert batch is not None
    assert batch.used_at is None
    assert store.consume_batch(conn, bid, token, T0) == "ok"
    assert store.check_batch(conn, bid, token, T0) == "used"
    batch = store.get_batch(conn, bid)
    assert batch is not None
    assert batch.used_at == T0


def test_batch_functions_reject_naive_now(conn: sqlite3.Connection) -> None:
    bid, token = store.create_batch(conn, [_verdict(conn)], T0, timedelta(hours=48))
    naive = datetime(2026, 10, 26, 6, 0)  # noqa: DTZ001
    with pytest.raises(ValueError, match="naive"):
        store.check_batch(conn, bid, token, naive)
    with pytest.raises(ValueError, match="naive"):
        store.consume_batch(conn, bid, token, naive)
    with pytest.raises(ValueError, match="naive"):
        store.deploys_since(conn, naive)


def test_token_stored_hashed(conn: sqlite3.Connection) -> None:
    _, token = store.create_batch(conn, [_verdict(conn)], T0, timedelta(hours=48))
    dump = "\n".join(conn.iterdump())
    assert token not in dump


def test_create_batch_links_verdicts(conn: sqlite3.Connection) -> None:
    a, b = _verdict(conn, "a"), _verdict(conn, "b")
    other = _verdict(conn, "c")
    bid, _ = store.create_batch(conn, [a, b], T0, timedelta(hours=48))
    batch = store.get_batch(conn, bid)
    assert batch is not None
    assert batch.verdict_ids == [a, b]
    assert batch.expires_at == T0 + timedelta(hours=48)
    assert [v.id for v in store.get_batch_verdicts(conn, bid)] == [a, b]
    assert store.get_batch_verdicts(conn, "missing") == []
    latest = store.latest_verdict(conn, "c", "sha256:new")
    assert latest is not None
    assert latest.id == other
    assert latest.batch_id is None


def test_rebatching_a_verdict_raises_and_leaves_first_batch_intact(conn: sqlite3.Connection) -> None:
    a, b = _verdict(conn, "a"), _verdict(conn, "b")
    first, _ = store.create_batch(conn, [a], T0, timedelta(hours=48))
    with pytest.raises(ValueError, match="already in a batch"):
        store.create_batch(conn, [b, a], T0, timedelta(hours=48))
    assert [v.id for v in store.get_batch_verdicts(conn, first)] == [a]
    # b's link and the second batch row were rolled back with the failed transaction
    latest_b = store.latest_verdict(conn, "b", "sha256:new")
    assert latest_b is not None
    assert latest_b.batch_id is None
    assert conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 1


def test_unknown_verdict_id_raises(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="does not exist"):
        store.create_batch(conn, [12345], T0, timedelta(hours=48))
    assert conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 0


def test_duplicate_verdict_id_raises_up_front(conn: sqlite3.Connection) -> None:
    a = _verdict(conn)
    with pytest.raises(ValueError, match="duplicate verdict id"):
        store.create_batch(conn, [a, a], T0, timedelta(hours=48))
    assert conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 0


def test_empty_batch_raises(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="at least one"):
        store.create_batch(conn, [], T0, timedelta(hours=48))


def test_assert_batch_members(conn: sqlite3.Connection) -> None:
    a, b, c = _verdict(conn, "a"), _verdict(conn, "b"), _verdict(conn, "c")
    first, _ = store.create_batch(conn, [a, b], T0, timedelta(hours=48))
    second, _ = store.create_batch(conn, [c], T0, timedelta(hours=48))
    store.assert_batch_members(conn, first, [a, b])
    store.assert_batch_members(conn, first, [])
    with pytest.raises(ValueError, match="not part of batch"):
        store.assert_batch_members(conn, first, [a, c])
    with pytest.raises(ValueError, match="not part of batch"):
        store.assert_batch_members(conn, second, [999])


def test_get_batch_missing(conn: sqlite3.Connection) -> None:
    assert store.get_batch(conn, "nope") is None


def test_verdict_roundtrip_and_latest(conn: sqlite3.Connection) -> None:
    assert store.latest_verdict(conn, "prometheus", "sha256:new") is None
    _verdict(conn)
    second = _verdict(conn)
    rec = store.latest_verdict(conn, "prometheus", "sha256:new")
    assert rec is not None
    assert rec.id == second
    assert rec.details == {"risks": ["none"], "n": 1}
    assert rec.created_at == T0
    assert rec.created_at.tzinfo is not None
    assert rec.running_version == "v3.1.0"


def test_record_decision_same_is_noop_and_conflict_raises(conn: sqlite3.Connection) -> None:
    vid = _verdict(conn)
    store.record_decision(conn, vid, True, T0)
    store.record_decision(conn, vid, True, T0 + timedelta(hours=1))
    with pytest.raises(ValueError, match="opposite decision"):
        store.record_decision(conn, vid, False, T0 + timedelta(hours=2))
    rows = conn.execute("SELECT approved, decided_at FROM decisions WHERE verdict_id = ?", (vid,)).fetchall()
    assert [(r["approved"], r["decided_at"]) for r in rows] == [(1, T0.isoformat(timespec="microseconds"))]


def test_record_decision_unknown_verdict_violates_fk(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        store.record_decision(conn, 999, True, T0)


def test_save_deploy_unknown_verdict_violates_fk(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        store.save_deploy(conn, verdict_id=999, now=T0, outcome="ok", running_digest=None, detail="")


def test_invalid_verdict_and_outcome_strings_raise(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="verdict"):
        store.save_verdict(
            conn,
            container="c",
            running_digest="a",
            candidate_digest="b",
            running_version=None,
            candidate_version=None,
            verdict="maybe",  # type: ignore[arg-type]
            summary="",
            details={},
            now=T0,
        )
    vid = _verdict(conn)
    with pytest.raises(ValueError, match="outcome"):
        store.save_deploy(
            conn,
            verdict_id=vid,
            now=T0,
            outcome="great",  # type: ignore[arg-type]
            running_digest=None,
            detail="",
        )
    did = store.save_deploy(conn, verdict_id=vid, now=T0, outcome="pending_verify", running_digest=None, detail="")
    with pytest.raises(ValueError, match="outcome"):
        store.update_deploy(conn, did, "great", None, "")  # type: ignore[arg-type]
    assert conn.execute("SELECT COUNT(*) FROM verdicts").fetchone()[0] == 1


def test_check_constraints_reject_bad_values_written_directly(conn: sqlite3.Connection) -> None:
    vid = _verdict(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO deploys (verdict_id, started_at, outcome, detail) VALUES (?, 'x', 'bogus', '')", (vid,)
        )


def test_pending_verifications_skips_and_logs_bad_row(
    conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    vid = _verdict(conn)
    good = store.save_deploy(conn, verdict_id=vid, now=T0, outcome="pending_verify", running_digest=None, detail="")
    with conn:
        cur = conn.execute(
            "INSERT INTO deploys (verdict_id, started_at, outcome, detail)"
            " VALUES (?, 'not-a-date', 'pending_verify', '')",
            (vid,),
        )
    bad = cur.lastrowid
    with caplog.at_level(logging.ERROR, logger="src.upgrades.store"):
        got = store.pending_verifications(conn)
    assert [d.id for d in got] == [good]
    assert any(f"id={bad}" in r.getMessage() for r in caplog.records)


def test_pending_verifications_lists_only_pending(conn: sqlite3.Connection) -> None:
    vid = _verdict(conn)
    pending = store.save_deploy(conn, verdict_id=vid, now=T0, outcome="pending_verify", running_digest=None, detail="")
    done = store.save_deploy(conn, verdict_id=vid, now=T0, outcome="ok", running_digest="sha256:new", detail="")
    assert [d.id for d in store.pending_verifications(conn)] == [pending]
    store.update_deploy(conn, pending, "digest_mismatch", "sha256:old", "still old")
    assert store.pending_verifications(conn) == []
    updated = {d.id: d for d in store.deploys_since(conn, T0)}
    assert updated[pending].outcome == "digest_mismatch"
    assert updated[pending].running_digest == "sha256:old"
    assert updated[done].outcome == "ok"


def test_update_deploy_unknown_id_raises(conn: sqlite3.Connection) -> None:
    with pytest.raises(LookupError):
        store.update_deploy(conn, 999, "ok", None, "")


def test_deploys_since_filters_by_start_time(conn: sqlite3.Connection) -> None:
    vid = _verdict(conn)
    old = store.save_deploy(
        conn, verdict_id=vid, now=T0 - timedelta(days=2), outcome="ok", running_digest="d", detail=""
    )
    new = store.save_deploy(conn, verdict_id=vid, now=T0, outcome="failed", running_digest=None, detail="boom")
    got = store.deploys_since(conn, T0 - timedelta(hours=1))
    assert [d.id for d in got] == [new]
    assert got[0].started_at == T0
    assert {d.id for d in store.deploys_since(conn, T0 - timedelta(days=3))} == {old, new}


def test_deploys_since_orders_by_start_time_and_handles_other_zones(conn: sqlite3.Connection) -> None:
    vid = _verdict(conn)
    later = store.save_deploy(
        conn, verdict_id=vid, now=T0 + timedelta(hours=1), outcome="ok", running_digest="d", detail=""
    )
    earlier = store.save_deploy(conn, verdict_id=vid, now=T0, outcome="ok", running_digest="d", detail="")
    cest = timezone(timedelta(hours=2))
    got = store.deploys_since(conn, (T0 - timedelta(minutes=1)).astimezone(cest))
    assert [d.id for d in got] == [earlier, later]


def test_get_verdict_and_get_deploy_round_trip(conn: sqlite3.Connection) -> None:
    vid = _verdict(conn)
    did = store.save_deploy(conn, verdict_id=vid, now=T0, outcome="pending_verify", running_digest=None, detail="")
    verdict = store.get_verdict(conn, vid)
    deploy = store.get_deploy(conn, did)
    assert verdict is not None
    assert verdict.container == "prometheus"
    assert verdict.candidate_digest == "sha256:new"
    assert deploy is not None
    assert deploy.verdict_id == vid
    assert deploy.outcome == "pending_verify"


def test_get_verdict_and_get_deploy_unknown_id_is_none(conn: sqlite3.Connection) -> None:
    assert store.get_verdict(conn, 999) is None
    assert store.get_deploy(conn, 999) is None


def test_finish_deploy_is_compare_and_set(conn: sqlite3.Connection) -> None:
    vid = _verdict(conn)
    did = store.save_deploy(conn, verdict_id=vid, now=T0, outcome="pending_verify", running_digest=None, detail="")
    assert store.finish_deploy(conn, did, "ok", "sha256:new", "fine") is True
    assert store.finish_deploy(conn, did, "failed", None, "late") is False
    deploy = store.get_deploy(conn, did)
    assert deploy is not None
    assert (deploy.outcome, deploy.detail) == ("ok", "fine")
    with pytest.raises(LookupError):
        store.finish_deploy(conn, 999, "ok", None, "")
    with pytest.raises(ValueError, match="outcome"):
        store.finish_deploy(conn, did, "bogus", None, "")  # type: ignore[arg-type]


def test_latest_verdict_for_container_is_newest_of_any_kind(conn: sqlite3.Connection) -> None:
    assert store.latest_verdict_for_container(conn, "prometheus") is None
    first = _verdict(conn, "prometheus", "sha256:one")
    store.create_batch(conn, [first], T0, timedelta(hours=48))
    newest = _verdict(conn, "prometheus", "sha256:two")
    _verdict(conn, "grafana", "sha256:three")
    latest = store.latest_verdict_for_container(conn, "prometheus")
    assert latest is not None
    assert latest.id == newest
    assert latest.candidate_digest == "sha256:two"


def test_a_later_hold_is_the_latest_verdict(conn: sqlite3.Connection) -> None:
    live = _verdict(conn, "prometheus", "sha256:one")
    store.create_batch(conn, [live], T0, timedelta(hours=48))
    held = store.save_verdict(
        conn,
        container="prometheus",
        running_digest="sha256:old",
        candidate_digest="sha256:one",
        running_version=None,
        candidate_version=None,
        verdict="hold",
        summary="regression reported",
        details={},
        now=T0,
    )
    latest = store.latest_verdict_for_container(conn, "prometheus")
    assert latest is not None
    assert latest.id == held


def test_deploys_for_verdicts(conn: sqlite3.Connection) -> None:
    a, b, c = _verdict(conn, "a"), _verdict(conn, "b"), _verdict(conn, "c")
    da = store.save_deploy(conn, verdict_id=a, now=T0, outcome="skipped", running_digest=None, detail="x")
    store.save_deploy(conn, verdict_id=c, now=T0, outcome="failed", running_digest=None, detail="y")
    assert [d.id for d in store.deploys_for_verdicts(conn, [a, b])] == [da]
    assert store.deploys_for_verdicts(conn, []) == []


def test_a_triggering_row_settles_once(conn: sqlite3.Connection) -> None:
    vid = _verdict(conn)
    did = store.save_deploy(
        conn,
        verdict_id=vid,
        now=T0,
        outcome="triggering",
        running_digest="sha256:old",
        detail="deploy triggering",
        trigger_state="triggering",
    )
    assert [d.id for d in store.triggering_deploys(conn)] == [did]
    assert store.pending_verifications(conn) == []
    assert store.settle_trigger(conn, did, "triggered", "deploy triggered", now=T0) is True
    assert store.settle_trigger(conn, did, "interrupted", "too late", now=T0) is False
    deploy = store.get_deploy(conn, did)
    assert deploy is not None
    assert (deploy.outcome, deploy.trigger_state, deploy.detail, deploy.running_digest) == (
        "pending_verify",
        "triggered",
        "deploy triggered",
        "sha256:old",
    )
    assert store.triggering_deploys(conn) == []
    assert [d.id for d in store.pending_verifications(conn)] == [did]
    with pytest.raises(LookupError):
        store.settle_trigger(conn, 999, "triggered", "", now=T0)
    for bad in ("bogus", "triggering"):
        with pytest.raises(ValueError, match="trigger_state"):
            store.settle_trigger(conn, did, bad, "", now=T0)  # type: ignore[arg-type]


def test_settling_records_when_the_trigger_ended(conn: sqlite3.Connection) -> None:
    vid = _verdict(conn)
    kw = {"verdict_id": vid, "now": T0, "running_digest": "sha256:old", "detail": "deploy triggering"}
    did = store.save_deploy(conn, outcome="triggering", trigger_state="triggering", **kw)  # type: ignore[arg-type]
    direct = store.save_deploy(conn, outcome="pending_verify", **kw)  # type: ignore[arg-type]
    unsettled = store.get_deploy(conn, did)
    assert unsettled is not None and unsettled.settled_at is None
    ended = T0 + timedelta(minutes=10)
    assert store.settle_trigger(conn, did, "triggered", "deploy triggered", now=ended)
    assert not store.settle_trigger(conn, did, "interrupted", "too late", now=ended + timedelta(hours=1))
    settled = store.get_deploy(conn, did)
    assert settled is not None and settled.settled_at == ended  # the first settle wins; a late one changes nothing
    never_triggered = store.get_deploy(conn, direct)
    assert never_triggered is not None and never_triggered.settled_at is None
    with pytest.raises(ValueError, match="naive"):
        store.settle_trigger(conn, did, "triggered", "", now=datetime(2026, 10, 26))  # noqa: DTZ001


def test_connect_adds_settled_at_to_an_existing_store(tmp_path: Path) -> None:
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.executescript(
        "CREATE TABLE deploys (id INTEGER PRIMARY KEY AUTOINCREMENT, verdict_id INTEGER NOT NULL,"
        " started_at TEXT NOT NULL, outcome TEXT NOT NULL, running_digest TEXT, detail TEXT NOT NULL,"
        " trigger_state TEXT);"
        "INSERT INTO deploys (verdict_id, started_at, outcome, running_digest, detail, trigger_state)"
        " VALUES (1, '2026-10-26T06:00:00.000000+00:00', 'pending_verify', NULL, 'x', 'triggered');"
    )
    old.commit()
    old.close()
    for _ in range(2):  # idempotent: the second connect finds the column already there
        conn = store.connect(path)
        deploy = store.get_deploy(conn, 1)
        assert deploy is not None and deploy.settled_at is None and deploy.started_at == T0
        conn.close()


def test_trigger_state_defaults_to_none_and_is_validated(conn: sqlite3.Connection) -> None:
    vid = _verdict(conn)
    did = store.save_deploy(conn, verdict_id=vid, now=T0, outcome="skipped", running_digest=None, detail="x")
    deploy = store.get_deploy(conn, did)
    assert deploy is not None and deploy.trigger_state is None
    with pytest.raises(ValueError, match="trigger_state"):
        store.save_deploy(
            conn,
            verdict_id=vid,
            now=T0,
            outcome="triggering",
            running_digest=None,
            detail="",
            trigger_state="bogus",  # type: ignore[arg-type]
        )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO deploys (verdict_id, started_at, outcome, detail, trigger_state)"
            " VALUES (?, 'x', 'triggering', '', 'bogus')",
            (vid,),
        )


def test_last_success_is_a_single_row(conn: sqlite3.Connection) -> None:
    assert store.get_last_success(conn) is None
    store.set_last_success(conn, T0)
    assert store.get_last_success(conn) == T0
    store.set_last_success(conn, T0 + timedelta(days=1))
    assert store.get_last_success(conn) == T0 + timedelta(days=1)
    assert conn.execute("SELECT COUNT(*) FROM advisor_state").fetchone()[0] == 1
    with pytest.raises(ValueError, match="naive"):
        store.set_last_success(conn, datetime(2026, 1, 1))  # noqa: DTZ001


def test_connect_readonly_cannot_write(tmp_path: Path) -> None:
    path = str(tmp_path / "u.db")
    rw = store.connect(path)
    vid = _verdict(rw)
    rw.close()

    ro = store.connect_readonly(path)
    try:
        record = store.get_verdict(ro, vid)
        assert record is not None and record.container == "prometheus"  # rows read back as sqlite3.Row
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            _verdict(ro)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            store.set_last_success(ro, T0)
    finally:
        ro.close()
    assert store.get_last_success(store.connect(path)) is None


def test_connect_readonly_never_creates_a_missing_file(tmp_path: Path) -> None:
    path = tmp_path / "absent.db"
    with pytest.raises(sqlite3.OperationalError):
        store.connect_readonly(str(path)).execute("SELECT 1 FROM verdicts")
    assert not path.exists()


def test_connect_readonly_path_with_special_characters(tmp_path: Path) -> None:
    """The path goes into a file: URI, so '?', '#' and spaces must not end it early."""
    path = str(tmp_path / "advisor dir?#" / "u.db")
    Path(path).parent.mkdir()
    store.connect(path).close()
    ro = store.connect_readonly(path)
    assert ro.execute("SELECT COUNT(*) FROM verdicts").fetchone()[0] == 0
    ro.close()


def test_latest_verdicts_one_per_container_newest_first(conn: sqlite3.Connection) -> None:
    _verdict(conn, "prometheus", "sha256:a")
    newer_prom = store.save_verdict(
        conn,
        container="prometheus",
        running_digest="sha256:old",
        candidate_digest="sha256:b",
        running_version="v3.1.0",
        candidate_version="v3.2.0",
        verdict="hold",
        summary="regression reported",
        details={},
        now=T0 + timedelta(days=2),
    )
    homepage = _verdict(conn, "homepage", "sha256:c")
    verdicts = store.latest_verdicts(conn)
    assert [(v.container, v.id) for v in verdicts] == [("prometheus", newer_prom), ("homepage", homepage)]
    assert verdicts[0].verdict == "hold"


def test_latest_verdicts_empty_store(conn: sqlite3.Connection) -> None:
    assert store.latest_verdicts(conn) == []


def _save(
    conn: sqlite3.Connection,
    *,
    container: str = "traefik",
    running: str = "sha256:old",
    candidate: str = "sha256:new",
    verdict: str = "needs_you",
    summary: str = "minor bump",
    details: dict[str, object] | None = None,
    now: datetime = T0,
) -> int:
    return store.save_verdict(
        conn,
        container=container,
        running_digest=running,
        candidate_digest=candidate,
        running_version="v3.7.19",
        candidate_version="v3.8.0",
        verdict=verdict,  # type: ignore[arg-type]
        summary=summary,
        details=details if details is not None else {"verdict": verdict, "summary": summary},
        now=now,
    )


def test_verdict_for_is_the_newest_row_of_the_exact_digest_pair(conn: sqlite3.Connection) -> None:
    first = _save(conn)
    newest = _save(conn, now=T0 + timedelta(days=1))
    _save(conn, running="sha256:other")  # another running digest
    _save(conn, candidate="sha256:newer")  # another candidate digest
    _save(conn, container="loki")  # another container
    found = store.verdict_for(conn, "traefik", "sha256:old", "sha256:new")
    assert found is not None and found.id == newest != first
    assert store.verdict_for(conn, "traefik", "sha256:old", "sha256:none") is None


def test_verdict_for_an_unreadable_row_is_none(conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture) -> None:
    vid = _save(conn)
    with conn:
        conn.execute("UPDATE verdicts SET created_at = 'not a date' WHERE id = ?", (vid,))
    with caplog.at_level(logging.ERROR):
        assert store.verdict_for(conn, "traefik", "sha256:old", "sha256:new") is None
    assert f"id={vid}" in caplog.text


def test_clone_verdict_copies_the_review_into_a_new_unbatched_row(conn: sqlite3.Connection) -> None:
    vid = _save(conn, details={"verdict": "needs_you", "summary": "minor bump", "links": ["https://x"]})
    store.create_batch(conn, [vid], T0, timedelta(days=8))
    clone = store.clone_verdict(conn, vid)
    assert clone != vid
    original, copy = store.get_verdict(conn, vid), store.get_verdict(conn, clone)
    assert original is not None and copy is not None
    assert original.batch_id is not None and copy.batch_id is None
    assert copy.model_dump(exclude={"id", "batch_id"}) == original.model_dump(exclude={"id", "batch_id"})
    assert copy.created_at == T0  # the review's own time, so its age still counts from the review
    # the clone is now the newest verdict of the container: the older link is superseded by the newer email
    latest = store.latest_verdict_for_container(conn, "traefik")
    assert latest is not None and latest.id == clone
    store.create_batch(conn, [clone], T0 + timedelta(days=5), timedelta(days=8))  # a clone can join a new batch


def test_clone_verdict_unknown_id_raises(conn: sqlite3.Connection) -> None:
    with pytest.raises(LookupError, match="no verdict with id 99"):
        store.clone_verdict(conn, 99)


def test_refresh_verdict_rewrites_the_review_in_place(conn: sqlite3.Connection) -> None:
    vid = _save(conn)
    bid, _ = store.create_batch(conn, [vid], T0, timedelta(days=8))
    later = T0 + timedelta(days=7)
    store.refresh_verdict(conn, vid, summary="still a minor bump", details={"verdict": "needs_you"}, now=later)
    v = store.get_verdict(conn, vid)
    assert v is not None
    expected = ("still a minor bump", {"verdict": "needs_you"}, later, bid)
    assert (v.summary, v.details, v.created_at, v.batch_id) == expected
    assert conn.execute("SELECT COUNT(*) FROM verdicts").fetchone()[0] == 1


def test_refresh_verdict_unknown_id_raises(conn: sqlite3.Connection) -> None:
    with pytest.raises(LookupError, match="no verdict with id 7"):
        store.refresh_verdict(conn, 7, summary="s", details={}, now=T0)


def test_a_batch_made_with_the_advisor_ttl_expires_eight_days_later(conn: sqlite3.Connection) -> None:
    bid, token = store.create_batch(conn, [_save(conn)], T0, timedelta(hours=192))
    batch = store.get_batch(conn, bid)
    assert batch is not None and batch.expires_at == T0 + timedelta(days=8)
    assert store.check_batch(conn, bid, token, T0 + timedelta(days=7, hours=23)) == "ok"
    assert store.check_batch(conn, bid, token, T0 + timedelta(days=8)) == "expired"


# ---------------------------------------------------------------------------
# What has been emailed (W3)
# ---------------------------------------------------------------------------

_OLD_VERDICTS_SQL = (
    "CREATE TABLE verdicts (id INTEGER PRIMARY KEY AUTOINCREMENT, container TEXT NOT NULL,"
    " running_digest TEXT NOT NULL, candidate_digest TEXT NOT NULL, running_version TEXT, candidate_version TEXT,"
    " verdict TEXT NOT NULL CHECK (verdict IN ('upgrade','hold','needs_you')), summary TEXT NOT NULL,"
    " details TEXT NOT NULL, created_at TEXT NOT NULL, batch_id TEXT);"
    "INSERT INTO verdicts (container, running_digest, candidate_digest, running_version, candidate_version, verdict,"
    " summary, details, created_at, batch_id) VALUES ('traefik', 'sha256:old', 'sha256:new', 'v3.7.19', 'v3.8.0',"
    " 'needs_you', 's', '{}', '2026-10-26T06:00:00.000000+00:00', 'b1');"
    "INSERT INTO verdicts (container, running_digest, candidate_digest, running_version, candidate_version, verdict,"
    " summary, details, created_at, batch_id) VALUES ('loki', 'sha256:old', 'sha256:new', NULL, NULL,"
    " 'hold', 'too new', '{}', '2026-10-26T06:00:00.000000+00:00', NULL);"
    "CREATE TABLE batches (id TEXT PRIMARY KEY, token_hash TEXT NOT NULL, created_at TEXT NOT NULL,"
    " expires_at TEXT NOT NULL, used_at TEXT);"
    "INSERT INTO batches VALUES ('b1', 'h', '2026-10-26T06:00:01.000000+00:00', '2026-10-28T06:00:01.000000+00:00',"
    " NULL);"
)


def test_connect_adds_notified_at_to_an_existing_store(tmp_path: Path) -> None:
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.executescript(_OLD_VERDICTS_SQL)
    old.commit()
    old.close()
    for _ in range(2):  # idempotent: the second connect finds the column already there
        conn = store.connect(path)
        v = store.get_verdict(conn, 1)
        assert v is not None and v.batch_id == "b1" and v.created_at == T0
        # Before this column every batch was made for an email, so a batched verdict was emailed when its batch was
        # made: the backfill keeps the first run after the upgrade from re-sending it as "urgent".
        assert v.notified_at == T0 + timedelta(seconds=1)
        held = store.get_verdict(conn, 2)
        assert held is not None and held.notified_at is None
        conn.close()
    conn = store.connect(path)
    assert store.was_notified(conn, "traefik", "sha256:new")
    assert not store.was_notified(conn, "loki", "sha256:new")
    conn.close()


def test_a_read_only_reader_of_a_store_without_notified_at_still_reads_verdicts(tmp_path: Path) -> None:
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.executescript(_OLD_VERDICTS_SQL)
    old.commit()
    old.close()
    conn = store.connect_readonly(path)  # the upgrade_status tool: no migration runs
    try:
        verdicts = store.latest_verdicts(conn)
    finally:
        conn.close()
    assert {v.container for v in verdicts} == {"traefik", "loki"}
    assert all(v.notified_at is None for v in verdicts)


def test_mark_notified_and_was_notified_go_by_container_and_candidate(conn: sqlite3.Connection) -> None:
    vid = _save(conn)
    _save(conn, container="loki")
    assert not store.was_notified(conn, "traefik", "sha256:new")
    store.mark_notified(conn, [vid], T0 + timedelta(hours=1))
    v = store.get_verdict(conn, vid)
    assert v is not None and v.notified_at == T0 + timedelta(hours=1)
    assert store.was_notified(conn, "traefik", "sha256:new")
    assert not store.was_notified(conn, "traefik", "sha256:newer")
    assert not store.was_notified(conn, "loki", "sha256:new")
    clone = store.clone_verdict(conn, vid)
    copy = store.get_verdict(conn, clone)
    assert copy is not None and copy.notified_at is None  # a clone has not been emailed yet
    assert store.was_notified(conn, "traefik", "sha256:new")  # but its candidate has
    store.mark_notified(conn, [], T0)  # nothing to mark is fine


def test_declined_is_a_rejection_of_any_verdict_for_that_candidate(conn: sqlite3.Connection) -> None:
    first = _save(conn)
    clone = store.clone_verdict(conn, first)
    other = _save(conn, container="loki")
    assert not store.declined(conn, "traefik", "sha256:new")
    store.record_decision(conn, other, True, T0)  # noqa: FBT003 - approved, not declined
    assert not store.declined(conn, "loki", "sha256:new")
    store.record_decision(conn, clone, False, T0)  # noqa: FBT003
    assert store.declined(conn, "traefik", "sha256:new")
    assert not store.declined(conn, "traefik", "sha256:newer")


def test_email_state_records_the_last_email_and_an_overdue_digest(conn: sqlite3.Connection) -> None:
    assert store.last_email_sent(conn) is None
    assert store.digest_overdue_since(conn) is None
    store.set_digest_overdue(conn, T0)
    store.set_digest_overdue(conn, T0 + timedelta(days=1))  # the first failure is kept
    assert store.digest_overdue_since(conn) == T0
    store.record_email_sent(conn, T0 + timedelta(days=1), digest=False)
    assert store.last_email_sent(conn) == T0 + timedelta(days=1)
    assert store.digest_overdue_since(conn) == T0  # an urgent email does not settle a missed digest
    store.record_email_sent(conn, T0 + timedelta(days=2), digest=True)
    assert store.last_email_sent(conn) == T0 + timedelta(days=2)
    assert store.digest_overdue_since(conn) is None
