"""Tests for what_changed: a real advisor SQLite file in tmp_path, Proxmox and Loki mocked with respx."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from langchain_core.tools import ToolException

from src.agent.tool_registry import enabled_specs
from src.agent.tools.what_changed import WhatChangedInput, parse_window, proxmox_changes, what_changed
from src.upgrades import store

PVE = "https://proxmox.test:8006/api2/json/nodes/proxmox"
LOKI_RANGE = "http://loki.test:3100/loki/api/v1/query_range"
NOW = datetime.now(UTC)

pytestmark = pytest.mark.integration


async def _call(**kwargs: Any) -> str:
    result: str = await what_changed.coroutine(**kwargs)  # type: ignore[misc]
    return result


@pytest.fixture(autouse=True)
def _use_mock_settings(mock_settings: Any) -> None:
    """Proxmox at proxmox.test and Loki at loki.test; no advisor DB unless a test adds one."""


@pytest.fixture
def advisor_db(tmp_path: Path, mock_settings: Any) -> Path:
    """One sonarr deploy two hours ago and one homepage deploy ten days ago (outside every window)."""
    path = tmp_path / "advisor.db"
    conn = store.connect(str(path))
    for container, running, candidate, deployed_at, outcome in (
        ("sonarr", "4.0.1", "4.0.2", NOW - timedelta(hours=2), "ok"),
        ("homepage", "v1.0.0", "v1.1.0", NOW - timedelta(days=10), "ok"),
    ):
        verdict_id = store.save_verdict(
            conn,
            container=container,
            running_digest=f"sha256:{running}",
            candidate_digest=f"sha256:{candidate}",
            running_version=running,
            candidate_version=candidate,
            verdict="upgrade",
            summary="s",
            details={},
            now=deployed_at - timedelta(hours=1),
        )
        store.save_deploy(
            conn,
            verdict_id=verdict_id,
            now=deployed_at,
            outcome=outcome,  # type: ignore[arg-type]
            running_digest=None,
            detail="verified healthy",
        )
    conn.close()
    mock_settings.upgrade_advisor_db_path = str(path)
    return path


def _task(kind: str, vmid: str, at: datetime, status: str = "OK") -> dict[str, Any]:
    return {"type": kind, "id": vmid, "user": "root@pam", "starttime": int(at.timestamp()), "status": status}


TASKS = [
    _task("vzdump", "113", NOW - timedelta(hours=5)),
    _task("qmstart", "101", NOW - timedelta(hours=1), status="unexpected status"),
    _task("aptupdate", "", NOW - timedelta(hours=3)),
]
GUESTS = {"qemu": [{"vmid": 101, "name": "media"}], "lxc": [{"vmid": 113, "name": "jellyfin"}]}


def _mock_proxmox(tasks: list[dict[str, Any]] = TASKS, guests_status: int = 200) -> respx.Route:
    route = respx.get(f"{PVE}/tasks").mock(return_value=httpx.Response(200, json={"data": tasks}))
    for kind, entries in GUESTS.items():
        respx.get(f"{PVE}/{kind}").mock(return_value=httpx.Response(guests_status, json={"data": entries}))
    return route


def _docker_event(action: str, name: str, at: datetime, **attrs: str) -> str:
    return json.dumps(
        {
            "Type": "container",
            "Action": action,
            "Actor": {"Attributes": {"name": name, **attrs}},
            "timeNano": int(at.timestamp() * 1_000_000_000),
        }
    )


def _mock_loki() -> respx.Route:
    at = NOW - timedelta(minutes=30)
    body = {
        "status": "success",
        "data": {
            "resultType": "streams",
            "result": [
                {
                    "stream": {"hostname": "media", "service_name": "docker-events"},
                    "values": [[str(int(at.timestamp() * 1e9)), _docker_event("die", "sonarr", at, exitCode="137")]],
                }
            ],
        },
    }
    return respx.get(LOKI_RANGE).mock(return_value=httpx.Response(200, json=body))


@respx.mock
async def test_merges_the_three_sources_into_one_timeline_oldest_first(advisor_db: Path) -> None:
    _mock_proxmox()
    _mock_loki()

    result = await _call(since="24h")

    assert "host: all" in result
    assert "Upgrade deploys: 1 (not filtered by host)" in result
    assert "Proxmox tasks: 3" in result
    assert "Container events: 1 from docker-events" in result
    timeline = [line for line in result.splitlines() if line.startswith("  [")]
    assert [line.split("] [")[1].split("]")[0] for line in timeline] == [
        "proxmox",  # vzdump, 5h ago
        "proxmox",  # aptupdate, 3h ago
        "deploy",  # sonarr, 2h ago
        "proxmox",  # qmstart, 1h ago
        "container",  # die, 30m ago
    ]
    assert "vzdump 113 (jellyfin) by root@pam: OK" in timeline[0]
    assert "aptupdate by root@pam: OK" in timeline[1]
    assert "sonarr 4.0.1 -> 4.0.2: ok: verified healthy" in timeline[2]
    assert "qmstart 101 (media) by root@pam: unexpected status" in timeline[3]
    assert "media/sonarr: die exitCode=137" in timeline[4]
    assert "homepage" not in result  # deployed ten days ago, outside the window


@respx.mock
async def test_proxmox_query_asks_for_the_window_and_running_tasks() -> None:
    route = _mock_proxmox()
    _mock_loki()

    before = datetime.now(UTC)
    await _call(since="6h")
    after = datetime.now(UTC)

    params = route.calls.last.request.url.params
    # Bounded by the clock around the call, not by module-level NOW, so a slow suite cannot drift it.
    since = int(params["since"])
    assert int((before - timedelta(hours=6)).timestamp()) <= since <= int((after - timedelta(hours=6)).timestamp())
    assert params["source"] == "all"


@respx.mock
async def test_host_filters_proxmox_and_loki_but_not_deploys(advisor_db: Path) -> None:
    _mock_proxmox()
    loki = _mock_loki()

    result = await _call(since="24h", host="media")

    assert "host: media" in result
    assert "qmstart 101 (media)" in result
    assert "vzdump" not in result
    assert "aptupdate" not in result  # the node's own task
    assert 'hostname="media"' in loki.calls.last.request.url.params["query"]
    assert "sonarr 4.0.1 -> 4.0.2" in result  # deploys record no host


@respx.mock
async def test_host_naming_the_node_keeps_the_nodes_own_tasks() -> None:
    _mock_proxmox()
    _mock_loki()

    result = await _call(since="24h", host="pve")  # host_key maps pve to proxmox, the node's name

    assert "aptupdate by root@pam" in result
    assert "vzdump" not in result


@respx.mock
async def test_unconfigured_source_is_a_line_and_the_rest_shows(mock_settings: Any) -> None:
    mock_settings.loki_url = ""
    _mock_proxmox()

    result = await _call()

    assert "Upgrade deploys: not configured (UPGRADE_ADVISOR_DB_PATH is empty)" in result
    assert "Container events: not configured (LOKI_URL is empty)" in result
    assert "Proxmox tasks: 3" in result


@respx.mock
async def test_a_failing_source_says_why_and_the_rest_shows(advisor_db: Path) -> None:
    respx.get(f"{PVE}/tasks").mock(return_value=httpx.Response(500, text="boom"))
    for kind in GUESTS:
        respx.get(f"{PVE}/{kind}").mock(return_value=httpx.Response(200, json={"data": []}))
    _mock_loki()

    result = await _call()

    assert "Proxmox tasks: unavailable: HTTP 500" in result
    assert "media/sonarr: die" in result
    assert "sonarr 4.0.1 -> 4.0.2" in result


@respx.mock
async def test_missing_advisor_file_is_unavailable(mock_settings: Any, tmp_path: Path) -> None:
    mock_settings.upgrade_advisor_db_path = str(tmp_path / "missing.db")
    _mock_proxmox()
    _mock_loki()

    result = await _call()

    assert f"Upgrade deploys: unavailable: file not found: {tmp_path / 'missing.db'}" in result


@respx.mock
async def test_guest_names_failing_without_host_is_a_note() -> None:
    _mock_proxmox(guests_status=500)
    _mock_loki()

    result = await _call()

    assert "Proxmox tasks: 3; guest names unavailable (HTTP 500)" in result
    assert "vzdump 113 by root@pam" in result


@respx.mock
async def test_guest_names_failing_with_host_makes_proxmox_unavailable() -> None:
    _mock_proxmox(guests_status=500)
    _mock_loki()

    result = await _call(host="media")

    assert "Proxmox tasks: unavailable: guest names failed (HTTP 500), needed for host" in result
    assert "media/sonarr: die" in result


@respx.mock
async def test_every_configured_source_failing_raises(advisor_db: Path, tmp_path: Path, mock_settings: Any) -> None:
    mock_settings.upgrade_advisor_db_path = str(tmp_path / "missing.db")
    respx.get(f"{PVE}/tasks").mock(return_value=httpx.Response(503))
    for kind in GUESTS:
        respx.get(f"{PVE}/{kind}").mock(return_value=httpx.Response(503))
    respx.get(LOKI_RANGE).mock(return_value=httpx.Response(503))

    with pytest.raises(ToolException, match="No change data: Upgrade deploys: unavailable.*Proxmox tasks: unavailable"):
        await _call()


async def test_no_source_configured_raises(mock_settings: Any) -> None:
    mock_settings.proxmox_url = ""
    mock_settings.loki_url = ""

    with pytest.raises(ToolException, match="No change source configured"):
        await _call()


@respx.mock
async def test_no_changes_says_so(mock_settings: Any) -> None:
    mock_settings.loki_url = ""
    _mock_proxmox(tasks=[])

    result = await _call()

    assert result.endswith("No changes found in the window.")


class TestParseWindow:
    def test_duration_counts_back_from_now(self) -> None:
        assert parse_window("6h", NOW) == NOW - timedelta(hours=6)

    def test_more_than_seven_days_is_refused(self) -> None:
        with pytest.raises(ToolException, match="more than 7 days"):
            parse_window("8d", NOW)

    def test_future_time_is_refused(self) -> None:
        with pytest.raises(ToolException, match="not in the past"):
            parse_window((NOW + timedelta(hours=1)).isoformat(), NOW)

    def test_bad_form_lists_the_accepted_forms(self) -> None:
        with pytest.raises(ToolException, match="accepted forms"):
            parse_window("yesterday", NOW)


class TestProxmoxChanges:
    def test_skips_a_task_without_a_start_time(self) -> None:
        assert proxmox_changes([{"type": "vzdump", "status": "OK"}], {}, "proxmox", None) == []

    def test_a_task_without_status_is_running(self) -> None:
        changes = proxmox_changes([_task("vzdump", "113", NOW, status="")], {"113": "jellyfin"}, "proxmox", None)
        assert changes[0].text == "vzdump 113 (jellyfin) by root@pam: running"


class TestRegistration:
    def test_host_rejects_query_syntax(self) -> None:
        with pytest.raises(ValueError, match="host"):
            WhatChangedInput(host='media"} or {a="b')

    def test_enabled_when_any_source_is_configured(self, mock_settings: Any) -> None:
        mock_settings.proxmox_url = ""
        mock_settings.loki_url = ""
        assert "what_changed" not in {s.name for s in enabled_specs(mock_settings, "mcp")}
        mock_settings.upgrade_advisor_db_path = "/data/advisor.db"
        assert "what_changed" in {s.name for s in enabled_specs(mock_settings, "mcp")}
        assert "what_changed" in {s.name for s in enabled_specs(mock_settings, "agent")}
