"""The public demo's fixture homelab (src/demo_fixture): the scenario, exporters, logs, backfill and server.

The stub-backed demo tools (Proxmox, PBS, Grafana) run here against the fixture app in the demo context. The
Prometheus- and Loki-backed ones need the real demo stack: scripts/demo_check.py runs every demo tool against it.
"""

from __future__ import annotations

import ast
import json
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from src.demo_fixture import apis, exporter, logs, targets
from src.demo_fixture import scenario as s
from src.demo_fixture.server import (  # pyright: ignore[reportPrivateUsage]
    MAX_REPLY_BYTES,
    PROMETHEUS_PATHS,
    QueryRefusedError,
    _allowed,
    check_query,
    create_app,
    create_scrape_app,
)

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = "http://demo-fixtures.test:8099"
# A Thursday, 2026-12-03 15:52 UTC: mid-cycle for immich-server, after last night's backups.
T = 1796313159.0


# --- The scenario ---


class TestScenario:
    def test_immich_server_dies_every_three_hours(self) -> None:
        kills = s.restart_times(T - s.DAY, T)
        assert len(kills) == 8
        assert all(b - a == s.RESTART_PERIOD for a, b in zip(kills, kills[1:], strict=False))
        assert all(k % s.HOUR == s.RESTART_OFFSET for k in kills)

    def test_its_state_follows_the_cycle(self) -> None:
        kill = s.last_restart(T)
        assert s.crash_state(kill + 10) == "restarting"
        assert s.crash_state(kill + s.RESTARTING_FOR + 5) == "starting"
        assert s.crash_state(kill + s.HOUR) == "healthy"
        assert s.crash_state(kill + s.RESTART_PERIOD - 60) == "unhealthy"

    def test_its_restart_counter_only_resets_when_the_container_is_recreated(self) -> None:
        created = s.recreated_at(T, s.container_index(s.CRASHING))  # this week's recreate, Monday 04:00
        values = [s.restarts_since_recreate(t) for t in range(created, created + s.WEEK, 600)]
        drops = [i for i, (a, b) in enumerate(zip(values, values[1:], strict=False)) if b < a]
        assert drops == [], "the counter fell inside a week"
        assert s.restarts_since_recreate(T) > 0

    def test_boots_are_in_the_past_and_within_a_month(self) -> None:
        for offset in (0, 97, 410):
            boot = s.month_boot(T, offset)
            assert T - 30 * s.DAY < boot <= T

    def test_the_immich_backup_fails_and_the_rest_succeed(self) -> None:
        immich = s.guest("immich")
        assert T - s.last_good_backup(immich, T) > 7 * s.DAY  # type: ignore[operator]
        for g in s.BACKED_UP:
            if g.vmid != s.FAILED_BACKUP:
                assert T - s.last_good_backup(g, T) < s.DAY  # type: ignore[operator]


# --- The exporters ---


def _families(text: str) -> dict[str, list[Any]]:
    return {f.name: f.samples for f in text_string_to_metric_families(text)}


class TestExporters:
    def test_every_scrape_parses_as_prometheus_text(self) -> None:
        for target in targets.TARGETS:
            if target.host == s.DOWN_EXPORTER_HOST:
                continue
            assert _families(target.render(T).text()), target

    def test_the_down_exporter_raises(self) -> None:
        with pytest.raises(exporter.ExporterDownError):
            exporter.node(s.DOWN_EXPORTER_HOST, T)

    def test_container_status_has_what_the_tool_joins_on(self) -> None:
        samples = exporter.containers(T).samples
        names = {name for name, _, _ in samples}
        assert {
            "container_state",
            "container_health",
            "container_restart_count",
            "container_image_outdated",
            "container_image_info",
            "portainer_exporter_last_scrape_timestamp",
        } <= names
        state = {
            lbl["container_name"]: (lbl["exported_hostname"], v) for n, lbl, v in samples if n == "container_state"
        }
        assert state["immich-server"][0] == "immich lxc"
        assert state["jellyfin"] == ("media vm", 1)

    def test_disk_power_state_carries_device_type_and_pool(self) -> None:
        samples = [x for x in exporter.disks(T).samples if x[0] == "disk_power_state"]
        assert len(samples) == len(s.DISKS)
        for _, labels, value in samples:
            assert labels["type"] == "hdd" and labels["pool"] in ("tank", "backup")
            assert labels["device_id"].startswith("/dev/disk/by-id/wwn-0x")
            assert value in (0, 1, 6)

    def test_counters_only_rise(self) -> None:
        def idle(t: float) -> float:
            return sum(
                v
                for n, lbl, v in exporter.node("proxmox", t).samples
                if n == "node_cpu_seconds_total" and lbl["mode"] == "idle"
            )

        rate = (idle(T + 300) - idle(T)) / 300 / s.NODE_CORES
        assert 0.5 < rate < 1.0  # idle fraction of a lightly loaded host

    def test_gatus_sees_immich_fail_while_it_restarts(self) -> None:
        def immich_up(t: float) -> float:
            return next(v for n, lbl, v in exporter.gatus(t).samples if lbl["name"] == "immich")

        kill = s.last_restart(T)
        assert immich_up(kill + 30) == 0
        assert immich_up(kill + s.HOUR) == 1


# --- Targets, config and backfill ---


class TestTargets:
    def test_the_committed_prometheus_config_is_generated_from_targets(self) -> None:
        committed = (ROOT / "demo" / "prometheus.yml").read_text()
        assert committed == targets.prometheus_yml(), (
            "run: uv run python -m src.demo_fixture.targets > demo/prometheus.yml"
        )

    def test_every_target_is_the_fixture(self) -> None:
        config = targets.prometheus_yml()
        addresses = {line.split("[", 1)[1].rstrip("]") for line in config.splitlines() if "targets: [" in line}
        assert addresses == {targets.FIXTURE_ADDRESS}

    def test_the_container_exporter_job_is_the_one_the_tool_filters_on(self) -> None:
        jobs = {t.job for t in targets.TARGETS}
        assert "container-status" in jobs  # containers.py: {job="container-status"}

    def test_backfill_is_openmetrics_with_target_labels(self) -> None:
        lines = list(targets.backfill(T))
        assert lines[-1] == "# EOF"
        body = lines[:-1]
        assert all(line.count(" ") >= 2 for line in body)  # name{labels} value timestamp
        up_down = [
            line
            for line in body
            if line.startswith("up{") and 'hostname="home-assistant"' in line and 'job="node_exporter"' in line
        ]
        assert up_down and all(" 0 " in line for line in up_down)
        state = next(line for line in body if line.startswith("container_state{"))
        assert 'job="container-status"' in state and 'hostname="infra"' in state

    def test_backfill_covers_a_week_of_disks_and_two_days_of_the_rest(self) -> None:
        def oldest(prefix: str) -> int:
            return min(int(line.rsplit(" ", 1)[1]) for line in targets.backfill(T) if line.startswith(prefix))

        assert T - oldest("disk_power_state{") >= 7 * s.DAY - targets.BACKFILL_STEP * 2
        assert T - oldest("container_state{") <= targets.BACKFILL_HOURS * s.HOUR + targets.BACKFILL_STEP * 2

    def test_honor_labels_keeps_the_probe_instance(self) -> None:
        probe = next(line for line in targets.backfill(T) if line.startswith("probe_success{"))
        assert 'instance="https://' in probe and "exported_instance" not in probe


# --- Logs ---


class TestLogs:
    def test_every_stream_has_the_four_labels(self) -> None:
        for key in logs.entries(T - s.HOUR, T):
            assert {k for k, _ in key} == {"hostname", "service_name", "container", "detected_level"}

    def test_each_oom_kill_is_logged_then_seen_by_docker(self) -> None:
        streams = logs.entries(T - 4 * s.HOUR, T)
        events = [
            json.loads(line)
            for key, values in streams.items()
            if ("service_name", "docker-events") in key
            for _, line in values
        ]
        dies = [e for e in events if e["Action"] == "die" and e["Actor"]["Attributes"]["name"] == s.CRASHING]
        assert dies and all(e["Actor"]["Attributes"]["exitCode"] == "137" and e["Type"] == "container" for e in dies)
        fatal = [
            ns
            for key, values in streams.items()
            if ("detected_level", "error") in key and ("service_name", s.CRASHING) in key
            for ns, line in values
            if "heap out of memory" in line
        ]
        assert len(fatal) == len(dies)

    def test_the_failed_backup_is_in_the_node_logs(self) -> None:
        streams = logs.entries(T - s.DAY, T)
        errors = [
            line
            for key, values in streams.items()
            if ("service_name", "vzdump") in key and ("detected_level", "error") in key
            for _, line in values
        ]
        assert errors and all(str(s.FAILED_BACKUP) in line for line in errors)

    def test_lines_are_a_function_of_time(self) -> None:
        assert logs.entries(T - s.HOUR, T) == logs.entries(T - s.HOUR, T)

    @respx.mock
    async def test_push_range_posts_to_loki(self) -> None:
        pushed = respx.post("http://loki.test:3100/loki/api/v1/push").respond(204)
        async with httpx.AsyncClient() as client:
            sent = await logs.push_range(client, "http://loki.test:3100", T - 25 * 60, T)
        assert sent > 0 and pushed.call_count == 3  # 25 minutes in 10-minute chunks
        body = json.loads(pushed.calls[0].request.content)
        assert all(
            set(stream["stream"]) == {"hostname", "service_name", "container", "detected_level"}
            for stream in body["streams"]
        )

    @respx.mock
    async def test_push_range_moves_past_chunks_loki_refuses_as_too_old(self) -> None:
        # After a restart the backfill overlaps what the last run wrote: Loki refuses the oldest chunk and
        # stores the rest. The pusher must carry on, or it retries that chunk every 15 s and the demo freezes.
        too_far_behind = httpx.Response(
            400, text="entry with timestamp 2026-12-08 09:46:51 ignored, reason: 'entry too far behind, ...'"
        )
        pushed = respx.post("http://loki.test:3100/loki/api/v1/push").mock(
            side_effect=[too_far_behind, httpx.Response(204), httpx.Response(204)]
        )
        async with httpx.AsyncClient() as client:
            sent = await logs.push_range(client, "http://loki.test:3100", T - 25 * 60, T)
        assert sent > 0 and pushed.call_count == 3

    @respx.mock
    async def test_push_range_raises_on_other_loki_errors(self) -> None:
        respx.post("http://loki.test:3100/loki/api/v1/push").respond(400, text="error parsing labels")
        async with httpx.AsyncClient() as client:
            with pytest.raises(httpx.HTTPStatusError):
                await logs.push_range(client, "http://loki.test:3100", T - 25 * 60, T)


# --- The server ---


@pytest.fixture
def upstream_calls() -> list[httpx.Request]:
    return []


@pytest.fixture
def fixture_app(upstream_calls: list[httpx.Request]) -> Iterator[TestClient]:
    def upstream(request: httpx.Request) -> httpx.Response:
        upstream_calls.append(request)
        return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": []}})

    app = create_app(
        "http://prom.test:9090",
        "http://loki.test:3100",
        clock=lambda: T,
        upstream_transport=httpx.MockTransport(upstream),
    )
    with TestClient(app) as client:
        yield client


class TestServer:
    def test_scrape_paths_are_on_the_scrape_app_only(self, fixture_app: TestClient) -> None:
        scrape = TestClient(create_scrape_app(clock=lambda: T))
        assert scrape.get("/metrics/containers").status_code == 200
        assert scrape.get("/metrics/node", params={"host": "media"}).status_code == 200
        assert scrape.get("/metrics/node", params={"host": s.DOWN_EXPORTER_HOST}).status_code == 503
        assert scrape.get("/metrics/nope").status_code == 404
        reply = scrape.get("/backfill")
        assert reply.status_code == 200 and reply.text.rstrip().endswith("# EOF")
        assert fixture_app.get("/metrics/containers").status_code == 404
        assert fixture_app.get("/backfill").status_code == 404

    def test_prometheus_scrapes_the_scrape_port(self) -> None:
        assert targets.FIXTURE_ADDRESS.endswith(":8091")

    def test_reads_are_forwarded_with_their_parameters(
        self, fixture_app: TestClient, upstream_calls: list[httpx.Request]
    ) -> None:
        assert fixture_app.get("/prometheus/api/v1/query", params={"query": "up"}).status_code == 200
        assert (
            fixture_app.get("/loki/loki/api/v1/query_range", params={"query": '{hostname="media"}'}).status_code == 200
        )
        assert [str(r.url) for r in upstream_calls] == [
            "http://prom.test:9090/api/v1/query?query=up",
            "http://loki.test:3100/loki/api/v1/query_range?query=%7Bhostname%3D%22media%22%7D",
        ]

    @pytest.mark.parametrize(
        "path",
        [
            "/prometheus/api/v1/admin/tsdb/delete_series",
            "/prometheus/api/v1/write",
            "/prometheus/-/quit",
            "/prometheus/federate",
            "/loki/loki/api/v1/push",
            "/loki/loki/api/v1/delete",
            "/loki/config",
        ],
    )
    def test_nothing_else_is_forwarded(
        self, fixture_app: TestClient, upstream_calls: list[httpx.Request], path: str
    ) -> None:
        assert fixture_app.get(path).status_code == 404
        assert upstream_calls == []

    @pytest.mark.parametrize(
        ("path", "allowed"),
        [
            ("api/v1/label/job/values", True),
            ("api/v1/query", True),
            ("api/v1/label/../../-/quit", False),  # a raw client could send this; httpx would normalise it
            ("api/v1/label/..", False),
            ("api/v1/query/extra", False),
            ("api/v1/admin/tsdb/snapshot", False),
        ],
    )
    def test_the_prometheus_allowlist(self, path: str, allowed: bool) -> None:
        assert _allowed(path, PROMETHEUS_PATHS) is allowed

    def test_writes_are_refused(self, fixture_app: TestClient, upstream_calls: list[httpx.Request]) -> None:
        assert fixture_app.post("/loki/loki/api/v1/push", json={}).status_code == 405
        assert fixture_app.post("/prometheus/api/v1/query", data={"query": "up"}).status_code == 405
        assert upstream_calls == []

    def test_unknown_guests_and_dashboards(self, fixture_app: TestClient) -> None:
        assert fixture_app.get("/proxmox/api2/json/nodes/pve/qemu/999/config").status_code == 500
        assert fixture_app.get("/grafana/api/dashboards/uid/network").status_code == 404


def test_the_fixture_package_imports_no_production_code() -> None:
    """The fixture runs beside production: it must not load settings, secrets or the agent."""
    for path in (ROOT / "src" / "demo_fixture").glob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("src"):
                assert node.module.startswith("src.demo_fixture"), (path.name, node.module)
            if isinstance(node, ast.Import):
                assert all(not a.name.startswith("src") or a.name.startswith("src.demo_fixture") for a in node.names)


# --- The stub-backed demo tools, run as a demo request against the fixture app ---


@pytest.fixture
def demo_tools_on_fixture(demo_settings: Any) -> Iterator[None]:
    """Route the fixture host to the fixture app, so the demo tools reach it as they would in production."""
    app = create_app(clock=lambda: T)
    transport = httpx.ASGITransport(app=app)

    async def to_app(request: httpx.Request) -> httpx.Response:
        async with httpx.AsyncClient(transport=transport, base_url=FIXTURE) as client:
            reply = await client.request(request.method, request.url.raw_path.decode(), headers=request.headers)
            return httpx.Response(reply.status_code, content=reply.content, headers=reply.headers)

    with respx.mock(assert_all_called=False) as router, patch("time.time", return_value=T), _tools_clock_at(T):
        router.route(host="demo-fixtures.test").mock(side_effect=to_app)
        yield


@contextmanager
def _tools_clock_at(t: float) -> Iterator[None]:
    """Freeze ``datetime.now()`` in every tool module, so ages such as "8d ago" do not drift with the real date.

    The tools import ``datetime`` by name, which a ``time.time`` patch does not reach (sre-agent#72).
    """

    class _RealInstances(type):
        """Keep ``isinstance(x, datetime)`` true for real datetimes inside the patched modules."""

        def __instancecheck__(cls, obj: object) -> bool:
            return isinstance(obj, datetime)

    class _Frozen(datetime, metaclass=_RealInstances):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
            return datetime.fromtimestamp(t, tz)

    with ExitStack() as stack:
        for name, module in list(sys.modules.items()):
            if name.startswith("src.agent.tools.") and getattr(module, "datetime", None) is datetime:
                stack.enter_context(patch.object(module, "datetime", _Frozen))
        yield


@pytest.fixture
def demo_settings(mock_settings: Any) -> Any:
    mock_settings.demo_enabled = True
    mock_settings.demo_fixture_url = FIXTURE
    mock_settings.demo_anthropic_api_key = "sk-ant-demo-key"
    return mock_settings


async def _run(name: str, arguments: dict[str, Any]) -> str:
    from src.agent.tool_registry import TOOL_SPECS, run_tool
    from src.config import demo_context

    spec = next(spec for spec in TOOL_SPECS if spec.name == name)
    with demo_context():
        return await run_tool(spec, arguments)


@pytest.mark.usefixtures("demo_tools_on_fixture")
class TestStubToolsInDemo:
    async def test_proxmox_lists_the_made_up_guests(self) -> None:
        answer = await _run("proxmox_list_guests", {})
        assert "8 guest(s) (7 running, 1 stopped)" in answer and "110 immich" in answer

    async def test_proxmox_guest_config_by_name(self) -> None:
        answer = await _run("proxmox_get_guest_config", {"name": "immich"})
        assert "mp0: /mnt/tank/photos" in answer

    async def test_proxmox_failed_tasks(self) -> None:
        answer = await _run("proxmox_list_tasks", {"errors_only": True})
        assert "unable to freeze container 110" in answer

    async def test_proxmox_node_status(self) -> None:
        answer = await _run("proxmox_node_status", {})
        assert "128.0 GiB" in answer and s.PVE_VERSION in answer

    async def test_pbs(self) -> None:
        assert "87.0%" in await _run("pbs_datastore_status", {})
        backups = await _run("pbs_list_backups", {})
        assert "CT/110: 9 backup(s)" in backups and "(8d ago)" in backups
        assert "backups:ct/110" in await _run("pbs_list_tasks", {"errors_only": True})

    async def test_grafana_alerts_and_rules(self) -> None:
        alerts = await _run("grafana_get_alerts", {})
        for name in ("ContainerRestarting", "BackupFailed", "TargetDown", "PBSDatastoreAlmostFull"):
            assert name in alerts
        rules = await _run("grafana_get_alert_rules", {})
        assert "10 alert rule(s)" in rules

    async def test_grafana_dashboards(self) -> None:
        assert "homelab-overview" in await _run("grafana_search_dashboards", {"query": "home"})
        by_name = await _run("grafana_get_dashboard", {"dashboard": "Home Server"})  # falls back to search
        assert "Dashboard: Home Server" in by_name


def test_rules_and_alerts_agree() -> None:
    firing = {r.name for r in apis.alert_rules(T) if r.state == "firing"}
    active = {a["labels"]["alertname"] for g in apis.grafana_alert_groups(T) for a in g["alerts"]}
    assert firing == active


# --- Query limits ---


class TestQueryCaps:
    NOW = T

    @pytest.mark.parametrize(
        "params",
        [
            {"start": str(T - 9 * s.DAY), "end": str(T), "step": "3600"},  # longer than the demo keeps
            {"start": str(T - 2 * s.DAY), "end": str(T), "step": "1"},  # 172800 points
            {"start": str(T - 2 * s.DAY), "end": str(T), "step": "0"},
            {"start": str(T - 2 * s.DAY), "end": str(T), "step": "soon"},
            {"start": "yesterday", "end": str(T)},
            {"start": str(T), "end": str(T - 60)},
            {"start": str(int((T - 9 * s.DAY) * 1e9)), "end": str(int(T * 1e9))},  # Loki nanoseconds, too long
            {"start": str(T - 9 * s.DAY)},  # no end: until now
            {"query": '{a="b"}', "limit": "5000"},
            {"query": '{a="b"}', "limit": "0"},
            {"query": '{a="b"}', "limit": "many"},
        ],
    )
    def test_refused(self, params: dict[str, str]) -> None:
        with pytest.raises(QueryRefusedError):
            check_query(params, self.NOW)

    @pytest.mark.parametrize(
        "params",
        [
            {"query": "up"},
            {"query": "up", "time": str(T)},
            {"start": str(T - 7 * s.DAY), "end": str(T), "step": "300"},
            {"start": str(T - s.HOUR), "end": str(T), "step": "15s"},
            {"start": "2026-12-03T10:00:00Z", "end": "2026-12-03T15:00:00Z", "step": "1m"},
            {"start": str(int((T - 6 * s.HOUR) * 1e9)), "end": str(int(T * 1e9)), "limit": "1000"},
        ],
    )
    def test_allowed(self, params: dict[str, str]) -> None:
        check_query(params, self.NOW)

    def test_a_refused_query_never_reaches_upstream(
        self, fixture_app: TestClient, upstream_calls: list[httpx.Request]
    ) -> None:
        reply = fixture_app.get(
            "/prometheus/api/v1/query_range",
            params={"query": "up", "start": str(T - 30 * s.DAY), "end": str(T), "step": "3600"},
        )
        assert reply.status_code == 400 and "7 days" in reply.json()["error"]
        reply = fixture_app.get("/loki/loki/api/v1/query_range", params={"query": '{a="b"}', "limit": "100000"})
        assert reply.status_code == 400
        assert upstream_calls == []


def _app_with_upstream(handler: Any) -> TestClient:
    return TestClient(
        create_app(
            "http://prom.test:9090",
            "http://loki.test:3100",
            clock=lambda: T,
            upstream_transport=httpx.MockTransport(handler),
        )
    )


def test_a_reply_over_the_size_limit_is_dropped() -> None:
    def huge(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * (MAX_REPLY_BYTES + 1))

    with _app_with_upstream(huge) as client:
        reply = client.get("/prometheus/api/v1/query", params={"query": "up"})
    assert reply.status_code == 502 and "too large" in reply.text


def test_a_slow_upstream_times_out() -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with _app_with_upstream(slow) as client:
        reply = client.get("/loki/loki/api/v1/query", params={"query": '{a="b"}'})
    assert reply.status_code == 504


async def test_the_agent_cannot_reach_the_scrape_port(demo_settings: Any) -> None:
    from src.agent.demo import DemoEgressRefusedError, install_egress_guard
    from src.config import demo_context

    install_egress_guard()
    with demo_context(), pytest.raises(DemoEgressRefusedError):
        async with httpx.AsyncClient() as client:
            await client.get("http://demo-fixtures.test:8091/backfill")


# --- The compose file: the shape production must have too ---


class TestComposeShape:
    @staticmethod
    def _compose() -> dict[str, Any]:
        import yaml

        loaded: dict[str, Any] = yaml.safe_load((ROOT / "demo" / "docker-compose.yml").read_text())
        return loaded

    def test_one_internal_network_and_no_published_ports(self) -> None:
        compose = self._compose()
        assert compose["networks"] == {"demo": {"internal": True}}
        for name, service in compose["services"].items():
            assert service["networks"] == ["demo"], name
            assert "ports" not in service and "network_mode" not in service, name

    def test_every_running_service_is_limited_and_restarts(self) -> None:
        for name, service in self._compose()["services"].items():
            if "profiles" in service:
                continue  # the one-shot check
            assert service["restart"] == "unless-stopped", name
            assert service["mem_limit"] and service["cpus"] and service["pids_limit"], name

    def test_prometheus_has_query_limits(self) -> None:
        command = " ".join(self._compose()["services"]["demo-prometheus"]["command"])
        for flag in (
            "--query.max-samples=",
            "--query.timeout=",
            "--query.max-concurrency=",
            "--storage.tsdb.retention.time=7d",
        ):
            assert flag in command

    def test_loki_has_query_limits(self) -> None:
        import yaml

        loki = yaml.safe_load((ROOT / "demo" / "loki.yml").read_text())
        limits = loki["limits_config"]
        for key in (
            "max_query_length",
            "max_query_series",
            "max_entries_limit_per_query",
            "query_timeout",
            "retention_period",
        ):
            assert key in limits
        assert limits["max_entries_limit_per_query"] <= 1000
        assert loki["querier"]["max_concurrent"] <= 4


@pytest.mark.parametrize("name", ["start", "end", "step", "limit", "query"])
def test_a_repeated_parameter_is_refused(
    name: str, fixture_app: TestClient, upstream_calls: list[httpx.Request]
) -> None:
    # Starlette reads the last value, the backends the first: a repeat could pass the check with one value and run
    # with the other, so a repeat is refused.
    params = {"query": "up", "start": str(T - s.HOUR), "end": str(T), "step": "60", "limit": "10"}
    pairs = [*params.items(), (name, str(T - 30 * s.DAY) if name == "start" else params[name])]
    reply = fixture_app.get("/prometheus/api/v1/query_range", params=pairs)
    assert reply.status_code == 400 and name in reply.json()["error"]
    assert upstream_calls == []
