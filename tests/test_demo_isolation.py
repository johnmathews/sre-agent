"""The public demo reads made-up data only (ADR-0008, ADR-0009): settings, outbound guard, tools and the demo agent."""

import contextlib
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import respx

from src.agent.demo import (
    DEMO_REFUSED,
    DEMO_TOOLS,
    DemoEgressRefusedError,
    build_demo_agent,
    demo_context,
    install_egress_guard,
)
from src.agent.tool_registry import TOOL_SPECS, run_tool
from src.config import DEMO_KEPT_FIELDS, Settings, demo_request, demo_view, get_settings

FIXTURE = "http://demo-fixtures.test:8099"
GATEWAY = "http://llm-gateway.test:4000"
FIXTURE_HOST = "demo-fixtures.test"

# One valid call per demo tool; each must reach the fixture host (and only it) or be refused.
DEMO_CALLS: dict[str, dict[str, Any]] = {
    "get_current_time": {},
    "prometheus_search_metrics": {"search_term": "cpu"},
    "prometheus_instant_query": {"query": "up"},
    "prometheus_range_query": {"query": "up"},
    "scrape_targets": {},
    "container_status": {},
    "grafana_get_alerts": {},
    "grafana_get_alert_rules": {},
    "grafana_get_dashboard": {"dashboard": "node"},
    "grafana_search_dashboards": {"query": "node"},
    "service_health": {"name": "jellyfin"},
    "proxmox_list_guests": {},
    "proxmox_get_guest_config": {"vmid": 100},
    "proxmox_node_status": {},
    "proxmox_list_tasks": {},
    "hdd_power_status": {},
    "loki_query_logs": {"query": '{app="x"}'},
    "loki_metric_query": {"query": 'count_over_time({app="x"}[5m])'},
    "loki_list_label_values": {"label": "app"},
    "loki_correlate_changes": {"reference_time": "now"},
    "pbs_datastore_status": {},
    "pbs_list_backups": {},
    "pbs_list_tasks": {},
}


@pytest.fixture(autouse=True)
def _guard() -> None:
    install_egress_guard()


@pytest.fixture
def demo_settings(mock_settings: Any) -> Any:
    mock_settings.demo_enabled = True
    mock_settings.demo_fixture_url = FIXTURE
    mock_settings.demo_anthropic_api_key = "sk-ant-demo-key"
    mock_settings.demo_model = "claude-sonnet-5-5"
    mock_settings.demo_max_turns = 8
    mock_settings.demo_daily_per_address = 10
    mock_settings.demo_daily_total = 100
    return mock_settings


class TestDemoSettings:
    def test_nothing_real_reaches_the_demo_view(self, demo_settings: Any) -> None:
        """Every real field set to a marker; only the listed demo fields may carry one into the demo view."""
        for name, field in Settings.model_fields.items():
            if name not in DEMO_KEPT_FIELDS and field.annotation is str:
                setattr(demo_settings, name, f"REAL-{name}")
        view = demo_view(demo_settings)
        leaked = {
            name: value for name, value in view.model_dump().items() if isinstance(value, str) and "REAL-" in value
        }
        assert leaked == {}

    def test_backends_point_at_the_fixture_server_and_the_rest_is_off(self, demo_settings: Any) -> None:
        view = demo_view(demo_settings)
        assert view.prometheus_url == f"{FIXTURE}/prometheus"
        assert view.proxmox_url == f"{FIXTURE}/proxmox"
        assert view.pbs_url == f"{FIXTURE}/pbs"
        assert view.loki_url == f"{FIXTURE}/loki"
        assert view.anthropic_api_key == "sk-ant-demo-key"
        assert view.anthropic_model == "claude-sonnet-5-5"
        assert view.conversation_history_dir == ""
        assert view.memory_db_path == ""
        assert view.documentation_mcp_url == ""
        assert view.documentation_mcp_token == ""
        assert view.upgrade_advisor_db_path == ""

    def test_get_settings_switches_inside_a_demo_request(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The real get_settings (no mock): its cache holds production settings, the switch sits above it."""
        for key, value in {
            "PROMETHEUS_URL": "http://prometheus.real:9090",
            "GRAFANA_URL": "http://grafana.real:3000",
            "GRAFANA_SERVICE_ACCOUNT_TOKEN": "real-token",
            "LLM_PROVIDER": "anthropic",
            "ANTHROPIC_API_KEY": "real-key",
            "DEMO_FIXTURE_URL": FIXTURE,
            "DEMO_ANTHROPIC_API_KEY": "sk-ant-demo-key",
        }.items():
            monkeypatch.setenv(key, value)
        get_settings.cache_clear()  # type: ignore[attr-defined]
        try:
            assert get_settings().prometheus_url == "http://prometheus.real:9090"
            with demo_context():
                assert demo_request.get() is True
                assert get_settings().prometheus_url == f"{FIXTURE}/prometheus"
                assert get_settings().grafana_service_account_token != "real-token"
                assert get_settings().anthropic_api_key == "sk-ant-demo-key"
            assert get_settings().anthropic_api_key == "real-key"
        finally:
            get_settings.cache_clear()  # type: ignore[attr-defined]


class TestEgressGuard:
    async def test_a_demo_request_cannot_reach_another_host(self, demo_settings: Any) -> None:
        with demo_context(), pytest.raises(DemoEgressRefusedError):
            async with httpx.AsyncClient() as client:
                await client.get("http://prometheus.real:9090/api/v1/query")

    def test_the_sync_client_is_guarded_too(self, demo_settings: Any) -> None:
        with demo_context(), pytest.raises(DemoEgressRefusedError), httpx.Client() as client:
            client.get("http://prometheus.real:9090/api/v1/query")

    @respx.mock
    async def test_the_fixture_host_is_allowed_and_production_is_untouched(self, demo_settings: Any) -> None:
        respx.get(f"{FIXTURE}/prometheus/api/v1/query").respond(200, json={})
        respx.get("http://prometheus.real:9090/api/v1/query").respond(200, json={})
        async with httpx.AsyncClient() as client:
            with demo_context():
                assert (await client.get(f"{FIXTURE}/prometheus/api/v1/query")).status_code == 200
            assert (await client.get("http://prometheus.real:9090/api/v1/query")).status_code == 200

    async def test_with_no_fixture_url_everything_is_refused(self, demo_settings: Any) -> None:
        demo_settings.demo_fixture_url = ""
        with demo_context(), pytest.raises(DemoEgressRefusedError):
            async with httpx.AsyncClient() as client:
                await client.get("http://anything.test/")


class TestDemoTools:
    def test_every_tool_is_either_offered_or_refused(self) -> None:
        """A new tool fails here until it is classified (and offered tools get a fixture-host test below)."""
        names = {spec.name for spec in TOOL_SPECS}
        assert DEMO_TOOLS.isdisjoint(DEMO_REFUSED)
        assert set(DEMO_TOOLS) | set(DEMO_REFUSED) == names
        assert set(DEMO_CALLS) == set(DEMO_TOOLS)
        for refused in ("runbook_search", "upgrade_status", "memory_record_incident", "sre_agent_get_conversation"):
            assert refused in DEMO_REFUSED

    @pytest.mark.parametrize("name", sorted(DEMO_CALLS))
    async def test_each_demo_tool_reaches_only_the_fixture_host(self, demo_settings: Any, name: str) -> None:
        spec = next(s for s in TOOL_SPECS if s.name == name)
        with respx.mock(assert_all_called=False) as router:
            router.route(host=FIXTURE_HOST).respond(200, json={})
            with demo_context():
                try:
                    await run_tool(spec, DEMO_CALLS[name])
                except DemoEgressRefusedError:
                    pytest.fail(f"{name} reached for a host other than the fixture server")
                except Exception:  # noqa: BLE001 - the fixtures here are empty; only where it went matters
                    pass
            hosts = {call.request.url.host for call in router.calls}  # read before respx resets on exit
        assert hosts <= {FIXTURE_HOST}
        if name != "get_current_time":
            assert hosts, f"{name} made no call: it did not read the demo settings"

    async def test_the_demo_tool_server_runs_every_tool_as_the_demo(self, demo_settings: Any) -> None:
        from src.agent.mcp_tools import build_sdk_tools

        seen: list[bool] = []

        async def record(*_: Any) -> str:
            seen.append(demo_request.get())
            return "ok"

        tools = build_sdk_tools(demo_view(demo_settings), demo=True)
        assert {t.name for t in tools} <= DEMO_TOOLS
        assert "runbook_search" not in {t.name for t in tools}
        with patch("src.agent.mcp_tools.run_tool", record):
            await tools[0].handler({})
        assert seen == [True]
        assert demo_request.get() is False


class TestDemoAgent:
    def test_built_with_its_own_key_model_turns_and_no_production_login(
        self, demo_settings: Any, tmp_path: Path
    ) -> None:
        agent = build_demo_agent(demo_settings)
        assert agent is not None
        options = agent.sdk_options
        assert options is not None
        assert options.model == "claude-sonnet-5-5"
        assert options.max_turns == 8
        assert set(options.mcp_servers) == {"sre"}  # no documentation MCP
        env = options.env
        assert env["ANTHROPIC_API_KEY"] == "sk-ant-demo-key"
        assert env["ANTHROPIC_AUTH_TOKEN"] == ""
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == ""
        config_dir = env["CLAUDE_CONFIG_DIR"]
        assert os.path.isdir(config_dir)
        assert os.listdir(config_dir) == []  # no credentials to fall back to

    def test_its_calls_go_to_the_demo_base_url_when_set(self, demo_settings: Any) -> None:
        """DEMO_ANTHROPIC_BASE_URL sends the demo's API-key calls to the LLM gateway, the demo's CLI only."""
        demo_settings.demo_anthropic_base_url = GATEWAY
        agent = build_demo_agent(demo_settings)
        assert agent is not None
        assert agent.sdk_options.env["ANTHROPIC_BASE_URL"] == GATEWAY
        assert agent.sdk_options.env["ANTHROPIC_API_KEY"] == "sk-ant-demo-key"

    def test_its_calls_go_to_anthropic_when_unset(self, demo_settings: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        """Unset, the CLI's base URL is blank: Anthropic's own API, whatever the process environment says."""
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://production-only.test")
        agent = build_demo_agent(demo_settings)
        assert agent is not None
        assert agent.sdk_options.env["ANTHROPIC_BASE_URL"] == ""

    def test_the_demo_base_url_never_reaches_the_production_agent(self, demo_settings: Any) -> None:
        """The chat path runs on the owner's login: it never goes to the gateway, set on the container or not."""
        from src.agent.sdk_agent import build_sdk_options

        demo_settings.demo_anthropic_base_url = GATEWAY
        env = build_sdk_options(demo_settings).env
        assert env["ANTHROPIC_BASE_URL"] == ""
        assert env["ANTHROPIC_API_URL"] == ""

    def test_the_demo_view_keeps_the_demo_base_url(self, demo_settings: Any) -> None:
        demo_settings.demo_anthropic_base_url = GATEWAY
        assert demo_view(demo_settings).demo_anthropic_base_url == GATEWAY

    @pytest.mark.parametrize(
        ("field", "value"),
        [("demo_enabled", False), ("demo_anthropic_api_key", ""), ("demo_model", ""), ("demo_fixture_url", "")],
    )
    def test_missing_demo_settings_mean_no_demo_agent(
        self, demo_settings: Any, field: str, value: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        setattr(demo_settings, field, value)
        assert build_demo_agent(demo_settings) is None
        if field != "demo_enabled":
            assert any(r.levelname == "ERROR" for r in caplog.records)


class TestDemoCliChild:
    """What the claude CLI child of a demo question is actually started with (the SDK's own transport)."""

    async def _spawn_args(self, demo_settings: Any, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
        import dataclasses
        import sys

        from claude_agent_sdk._internal.transport import subprocess_cli

        from src.agent.sdk_agent import invoke_sdk_agent

        monkeypatch.setenv("GRAFANA_SERVICE_ACCOUNT_TOKEN", "REAL-grafana")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "REAL-anthropic")
        agent = build_demo_agent(demo_settings)
        assert agent is not None
        monkeypatch.setenv("SET_AFTER_STARTUP_TOKEN", "REAL-late")  # the child's env is cleaned per call

        sent: list[Any] = []

        async def capture(*, prompt: str, options: Any) -> Any:
            sent.append(options)
            return
            yield  # an async generator that yields nothing

        # No reply from the fake query, so the call fails; only the options it sent matter.
        with demo_context(), patch("src.agent.sdk_agent.query", capture), contextlib.suppress(Exception):
            await invoke_sdk_agent(agent.sdk_options, "Is the NAS healthy?", session_id="d1")
        (options,) = sent
        spawned: dict[str, Any] = {}

        async def fake_open_process(cmd: list[str], **kwargs: Any) -> Any:
            spawned.update(kwargs, cmd=cmd)
            raise RuntimeError("not starting a CLI in a test")

        transport = subprocess_cli.SubprocessCLITransport(
            prompt="q", options=dataclasses.replace(options, cli_path=sys.executable)
        )
        with patch.object(subprocess_cli.anyio, "open_process", fake_open_process), contextlib.suppress(Exception):
            await transport.connect()  # stops at the spawn: fake_open_process raises
        assert spawned, "the transport never reached open_process"
        return spawned

    async def test_no_production_secret_reaches_the_cli(
        self, demo_settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = (await self._spawn_args(demo_settings, monkeypatch))["env"]
        leaked = {k: v for k, v in env.items() if "REAL-" in str(v)}
        assert leaked == {}
        assert env["ANTHROPIC_API_KEY"] == "sk-ant-demo-key"
        for name in ("ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "GRAFANA_SERVICE_ACCOUNT_TOKEN"):
            assert env[name] == ""

    async def test_the_cli_is_started_with_the_demo_base_url(
        self, demo_settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The base URL survives the per-call environment cleaning, so the spawned CLI really goes to the gateway."""
        demo_settings.demo_anthropic_base_url = GATEWAY
        env = (await self._spawn_args(demo_settings, monkeypatch))["env"]
        assert env["ANTHROPIC_BASE_URL"] == GATEWAY
        assert env["ANTHROPIC_API_KEY"] == "sk-ant-demo-key"

    async def test_no_builtin_tools_no_settings_and_an_empty_home(
        self, demo_settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spawned = await self._spawn_args(demo_settings, monkeypatch)
        cmd: list[str] = spawned["cmd"]
        assert cmd[cmd.index("--tools") + 1] == ""  # no built-in tool at all
        assert "--setting-sources=" in cmd  # no user or project settings
        allowed = cmd[cmd.index("--allowedTools") + 1].split(",")
        assert allowed == ["mcp__sre__*"]
        cwd = spawned["cwd"]
        assert cwd and os.path.isdir(cwd) and os.listdir(cwd) == []
        assert spawned["env"]["HOME"] == cwd


class TestGuardDetails:
    @respx.mock
    async def test_a_redirect_to_another_host_is_refused(self, demo_settings: Any) -> None:
        respx.get(f"{FIXTURE}/prometheus/moved").respond(302, headers={"Location": "http://prometheus.real:9090/x"})
        real = respx.get("http://prometheus.real:9090/x").respond(200, json={})
        with demo_context(), pytest.raises(DemoEgressRefusedError):
            async with httpx.AsyncClient(follow_redirects=True) as client:
                await client.get(f"{FIXTURE}/prometheus/moved")
        assert not real.called

    @respx.mock
    def test_a_sync_redirect_to_another_host_is_refused(self, demo_settings: Any) -> None:
        respx.get(f"{FIXTURE}/prometheus/moved").respond(302, headers={"Location": "http://prometheus.real:9090/x"})
        real = respx.get("http://prometheus.real:9090/x").respond(200, json={})
        with demo_context(), pytest.raises(DemoEgressRefusedError), httpx.Client(follow_redirects=True) as client:
            client.get(f"{FIXTURE}/prometheus/moved")
        assert not real.called

    async def test_the_refusal_does_not_name_the_host(self, demo_settings: Any) -> None:
        with demo_context(), pytest.raises(DemoEgressRefusedError) as refused:
            async with httpx.AsyncClient() as client:
                await client.get("http://prometheus.real:9090/")
        assert "prometheus.real" not in str(refused.value)

    async def test_an_sdk_failure_shows_the_demo_no_detail(self, demo_settings: Any) -> None:
        from src.agent.sdk_agent import stream_sdk_agent

        agent = build_demo_agent(demo_settings)
        assert agent is not None

        async def failing(*, prompt: str, options: Any) -> Any:
            raise RuntimeError("upstream said: token REAL-secret at http://prometheus.real")
            yield

        with demo_context(), patch("src.agent.sdk_agent.query", failing):
            events = [e async for e in stream_sdk_agent(agent.sdk_options, "q", session_id="d1")]
        errors = [e for e in events if e.get("type") == "error"]
        assert errors
        assert all("REAL-secret" not in str(e) and "prometheus.real" not in str(e) for e in errors)


class TestDemoErrorResults:
    """An SDK error result (spent or invalid key, rate limit, API error) reaches a demo visitor as the fixed message."""

    @staticmethod
    def _error_result() -> Any:
        from claude_agent_sdk import ResultMessage

        return ResultMessage(
            subtype="error_during_execution",
            duration_ms=10,
            duration_api_ms=5,
            is_error=True,
            num_turns=1,
            session_id="d1",
            result="Credit balance is too low for key REAL-key-id",
        )

    async def test_invoke_hides_an_error_result(self, demo_settings: Any) -> None:
        from src.agent.demo import DEMO_FAILURE_MESSAGE
        from src.agent.sdk_agent import invoke_sdk_agent

        agent = build_demo_agent(demo_settings)
        assert agent is not None
        result = self._error_result()

        async def errored(*, prompt: str, options: Any) -> Any:
            yield result

        with demo_context(), patch("src.agent.sdk_agent.query", errored):
            answer = await invoke_sdk_agent(agent.sdk_options, "q", session_id="d1")
        assert answer == DEMO_FAILURE_MESSAGE

    async def test_the_stream_hides_an_error_result(self, demo_settings: Any) -> None:
        from src.agent.demo import DEMO_FAILURE_MESSAGE
        from src.agent.sdk_agent import stream_sdk_agent

        agent = build_demo_agent(demo_settings)
        assert agent is not None
        result = self._error_result()

        async def errored(*, prompt: str, options: Any) -> Any:
            yield result

        with demo_context(), patch("src.agent.sdk_agent.query", errored):
            events = [e async for e in stream_sdk_agent(agent.sdk_options, "q", session_id="d1")]
        assert all("REAL-key-id" not in str(e) for e in events)
        assert [e["content"] for e in events if e["type"] == "answer"] == [DEMO_FAILURE_MESSAGE]


class TestDemoStatusLines:
    async def test_the_stream_shows_the_demo_no_model_text_as_status(self, demo_settings: Any) -> None:
        from claude_agent_sdk import AssistantMessage, TextBlock

        from src.agent.sdk_agent import stream_sdk_agent

        agent = build_demo_agent(demo_settings)
        assert agent is not None
        said = AssistantMessage(content=[TextBlock(text="API Error: 401 key REAL-key-id invalid")], model="m")

        async def talking(*, prompt: str, options: Any) -> Any:
            yield said

        with demo_context(), patch("src.agent.sdk_agent.query", talking):
            events = [e async for e in stream_sdk_agent(agent.sdk_options, "q", session_id="d1")]
        statuses = [e["content"] for e in events if e["type"] == "status"]
        assert statuses
        assert all("REAL-key-id" not in s and "API Error" not in s for s in statuses)


class TestDemoPrompt:
    """The demo's system prompt describes the made-up homelab and the demo's tools, and nothing of production."""

    @staticmethod
    def _prompt() -> str:
        from src.agent.sdk_agent import _DEMO_PROMPT_TEMPLATE  # pyright: ignore[reportPrivateUsage]

        return _DEMO_PROMPT_TEMPLATE

    def test_every_tool_it_names_is_a_demo_tool(self) -> None:
        import re

        from src.agent.tool_registry import TOOL_SPECS

        named = {m for m in re.findall(r"`([a-z_]+)`", self._prompt()) if m in {spec.name for spec in TOOL_SPECS}}
        assert named and named <= DEMO_TOOLS
        assert DEMO_TOOLS - named == set(), "every demo tool is described"

    def test_it_names_every_guest_and_container_of_the_scenario(self) -> None:
        from src.demo_fixture import scenario

        prompt = self._prompt()
        for guest in scenario.GUESTS:
            assert f"| {guest.vmid} | {guest.name} |" in prompt
        for container in scenario.CONTAINERS:
            assert container.name in prompt

    @pytest.mark.parametrize(
        "production_only",
        [
            "runbook_search",
            "truenas_",
            "memory_search",
            "memory_record",
            "memory_get",
            "memory_check",
            "search_docs",
            "mktxp",
            "mikrotik",
            "adguard",
            "network_ups_tools",
            "homeassistant_sensor_power",
            "tube-archivist",
            "open-webui",
            "80+ services",
            "Ansible",
            "nanoclaw",
            "tailscale",
            "cloudflared",
            "jellyfin lxc",
            "unbound",
            "key-server",
        ],
    )
    def test_it_mentions_nothing_only_production_has(self, production_only: str) -> None:
        assert production_only not in self._prompt()

    def test_a_demo_request_gets_the_demo_prompt(self, demo_settings: Any) -> None:
        from src.agent.sdk_agent import _build_system_prompt  # pyright: ignore[reportPrivateUsage]

        with patch("src.agent.sdk_agent._get_memory_context", return_value=""):
            with demo_context():
                demo_prompt = _build_system_prompt()
            production_prompt = _build_system_prompt()
        assert "public demo" in demo_prompt and "80+ services" not in demo_prompt
        assert "{current_time_full}" not in demo_prompt and "mcp__sre__get_current_time" in demo_prompt
        assert "80+ services" in production_prompt and "public demo" not in production_prompt
