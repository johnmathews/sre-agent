"""Integration tests for the image digest job: Grafana and Pushover mocked with respx, a real SQLite store.

These are the send rule's acceptance criteria (improvement plan W6, section 2): push only when something is
firing, and only when the set changed since the last digest or the last one is 7 or more days old.
"""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
import respx
from prometheus_client import REGISTRY

from src.digests import job, store
from src.incidents.pushover import PUSHOVER_URL
from tests.digests_helpers import GRAFANA_RULES_URL, allowlist_yaml, nanoclaw, rules_payload, stale, update

pytestmark = pytest.mark.integration

T0 = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)  # a Monday, 10:00 in Amsterdam


@pytest.fixture(autouse=True)
def _env(mock_settings: Any, tmp_path: Path) -> Iterator[respx.MockRouter]:
    allow = tmp_path / "allow.yml"
    allow.write_text(allowlist_yaml("open-webui", "navidrome"))
    mock_settings.upgrade_advisor_config_path = str(allow)
    mock_settings.incident_db_path = str(tmp_path / "incidents.db")
    with respx.mock(assert_all_called=False) as router:
        yield router


def _grafana(router: respx.MockRouter, payload: dict[str, Any]) -> respx.Route:
    return router.get(GRAFANA_RULES_URL).mock(return_value=httpx.Response(200, json=payload))


def _pushover(router: respx.MockRouter, *, ok: bool = True) -> respx.Route:
    if ok:
        return router.post(PUSHOVER_URL).mock(return_value=httpx.Response(200, json={"status": 1, "request": "r1"}))
    return router.post(PUSHOVER_URL).mock(
        return_value=httpx.Response(400, json={"status": 0, "errors": ["user key is invalid"]})
    )


def _count(status: str) -> float:
    return REGISTRY.get_sample_value("sre_assistant_image_digest_runs_total", {"status": status}) or 0.0


def _state(mock_settings: Any) -> store.DigestState | None:
    conn = store.connect(mock_settings.incident_db_path)
    try:
        return store.get_state(conn)
    finally:
        conn.close()


SOME = rules_payload(stale_alerts=[stale("iperf3", 31), stale("portainer", 63)], nanoclaw_alerts=[nanoclaw()])


async def test_no_push_when_nothing_is_firing(_env: respx.MockRouter, mock_settings: Any) -> None:
    _grafana(_env, rules_payload())
    push = _pushover(_env)
    before = _count("skipped")
    result = await job.run_image_digest(now=T0)
    assert result.status == "skipped"
    assert result.reason == "nothing firing"
    assert push.call_count == 0
    assert _count("skipped") == before + 1
    state = _state(mock_settings)
    assert state is not None and state.sent_at is None  # the run is recorded, no digest is


async def test_first_run_sends_one_push(_env: respx.MockRouter, mock_settings: Any) -> None:
    _grafana(_env, SOME)
    push = _pushover(_env)
    before = _count("sent")
    result = await job.run_image_digest(now=T0)
    assert result.status == "sent"
    assert push.call_count == 1
    form = parse_qs(push.calls.last.request.content.decode())
    assert form["title"] == ["Images: 2 behind, NanoClaw 2026.11.0"]
    assert form["url"] == ["https://grafana.example.com/d/image-freshness"]
    assert "Sent by the SRE agent's image digest" in form["message"][0]
    assert _count("sent") == before + 1
    state = _state(mock_settings)
    assert state is not None and state.sent_at == T0 and state.item_count == 3


async def test_same_set_next_run_sends_nothing(_env: respx.MockRouter) -> None:
    _grafana(_env, SOME)
    push = _pushover(_env)
    await job.run_image_digest(now=T0)
    result = await job.run_image_digest(now=T0 + timedelta(days=3))
    assert result.status == "skipped"
    assert "unchanged" in result.reason
    assert push.call_count == 1


async def test_days_behind_growing_is_not_a_change(_env: respx.MockRouter) -> None:
    route = _grafana(_env, SOME)
    push = _pushover(_env)
    await job.run_image_digest(now=T0)
    route.mock(
        return_value=httpx.Response(
            200,
            json=rules_payload(
                stale_alerts=[stale("iperf3", 34), stale("portainer", 66)], nanoclaw_alerts=[nanoclaw()]
            ),
        )
    )
    result = await job.run_image_digest(now=T0 + timedelta(days=3))
    assert result.status == "skipped"
    assert push.call_count == 1


async def test_a_changed_set_sends_again(_env: respx.MockRouter) -> None:
    route = _grafana(_env, SOME)
    push = _pushover(_env)
    await job.run_image_digest(now=T0)
    route.mock(
        return_value=httpx.Response(
            200,
            json=rules_payload(
                stale_alerts=[stale("iperf3", 34), stale("portainer", 66), stale("bazarr", 31)],
                nanoclaw_alerts=[nanoclaw()],
            ),
        )
    )
    result = await job.run_image_digest(now=T0 + timedelta(days=3))
    assert result.status == "sent"
    assert result.reason == "the set changed"
    assert push.call_count == 2


async def test_unchanged_for_seven_days_sends_again(_env: respx.MockRouter) -> None:
    _grafana(_env, SOME)
    push = _pushover(_env)
    await job.run_image_digest(now=T0)
    assert (await job.run_image_digest(now=T0 + timedelta(days=3))).status == "skipped"
    result = await job.run_image_digest(now=T0 + timedelta(days=7))
    assert result.status == "sent"
    assert "7 days" in result.reason
    assert push.call_count == 2


async def test_advised_containers_are_left_out(_env: respx.MockRouter) -> None:
    _grafana(_env, rules_payload(update_alerts=[update("open-webui")], stale_alerts=[stale("navidrome", 40)]))
    push = _pushover(_env)
    result = await job.run_image_digest(now=T0)
    assert result.status == "skipped"
    assert result.reason == "nothing firing"
    assert push.call_count == 0


async def test_failed_push_records_nothing(_env: respx.MockRouter, mock_settings: Any) -> None:
    _grafana(_env, SOME)
    failing = _pushover(_env, ok=False)
    before = _count("error")
    result = await job.run_image_digest(now=T0)
    assert result.status == "error"
    assert "user key is invalid" in result.reason
    assert _count("error") == before + 1
    state = _state(mock_settings)
    assert state is None or state.fingerprint is None

    tries = failing.call_count
    failing.mock(return_value=httpx.Response(200, json={"status": 1, "request": "r2"}))
    assert (await job.run_image_digest(now=T0 + timedelta(hours=1))).status == "sent"  # tried again
    assert failing.call_count == tries + 1


async def test_grafana_failure_is_an_error_and_sends_nothing(_env: respx.MockRouter) -> None:
    _env.get(GRAFANA_RULES_URL).mock(return_value=httpx.Response(502, text="bad gateway"))
    push = _pushover(_env)
    before = _count("error")
    result = await job.run_image_digest(now=T0)
    assert result.status == "error"
    assert "Grafana" in result.reason
    assert push.call_count == 0
    assert _count("error") == before + 1


async def test_all_three_rules_missing_is_an_error(_env: respx.MockRouter) -> None:
    _grafana(_env, {"status": "success", "data": {"groups": []}})
    push = _pushover(_env)
    result = await job.run_image_digest(now=T0)
    assert result.status == "error"
    assert "not found" in result.reason
    assert push.call_count == 0


async def test_dry_run_prints_the_push_and_records_nothing(_env: respx.MockRouter, mock_settings: Any) -> None:
    _grafana(_env, SOME)
    push = _pushover(_env)
    before = {s: _count(s) for s in ("sent", "skipped", "error")}
    result = await job.run_image_digest(dry_run=True, now=T0)
    assert result.status == "dry_run"
    assert result.would_send is True
    assert result.push is not None and result.push.title.startswith("Images:")
    assert push.call_count == 0
    assert _state(mock_settings) is None
    assert {s: _count(s) for s in before} == before


async def test_dry_run_without_a_store_still_decides(_env: respx.MockRouter, mock_settings: Any) -> None:
    mock_settings.incident_db_path = ""
    _grafana(_env, SOME)
    result = await job.run_image_digest(dry_run=True, now=T0)
    assert result.would_send is True
    assert "no store" in result.reason


async def test_real_run_without_a_store_is_an_error(_env: respx.MockRouter, mock_settings: Any) -> None:
    mock_settings.incident_db_path = ""
    _grafana(_env, SOME)
    push = _pushover(_env)
    result = await job.run_image_digest(now=T0)
    assert result.status == "error"
    assert "INCIDENT_DB_PATH" in result.reason
    assert push.call_count == 0


async def test_last_success_gauge_set_on_a_successful_run(_env: respx.MockRouter) -> None:
    _grafana(_env, rules_payload())
    await job.run_image_digest(now=T0)
    assert REGISTRY.get_sample_value("sre_assistant_image_digest_last_success_timestamp") == T0.timestamp()


def test_configured_needs_grafana_pushover_and_the_store(mock_settings: Any) -> None:
    assert job.is_image_digest_configured()
    for attr in ("grafana_url", "grafana_service_account_token", "pushover_app_token", "pushover_user_key"):
        saved = getattr(mock_settings, attr)
        setattr(mock_settings, attr, "")
        assert not job.is_image_digest_configured(), attr
        setattr(mock_settings, attr, saved)
    mock_settings.incident_db_path = ""
    assert not job.is_image_digest_configured()
