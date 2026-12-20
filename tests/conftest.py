"""Shared pytest configuration and fixtures."""

from collections.abc import Generator
from contextlib import ExitStack
from typing import Any
from unittest.mock import patch

import pytest

from src.config import Settings, get_settings


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-e2e",
        action="store_true",
        default=False,
        help="Run e2e tests that hit real services (requires .env with valid credentials)",
    )


def pytest_configure(config: pytest.Config) -> None:
    """Keep ``.env`` out of every non-e2e run from collection onwards.

    Some modules read settings at import (``runbooks.py`` builds the ``runbook_search`` description from
    ``source_dirs()``), and import happens at collection, before any fixture runs. So the block is set here, once the
    options are parsed, and the settings cache is cleared so nothing read earlier survives.
    """
    if config.getoption("--run-e2e"):
        return
    Settings.model_config["env_file"] = None
    get_settings.cache_clear()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--run-e2e"):
        return
    skip_e2e = pytest.mark.skip(reason="Need --run-e2e flag to run")
    for item in items:
        if "e2e" in item.keywords:
            item.add_marker(skip_e2e)


@pytest.fixture(autouse=True)
def _no_dotenv(request: pytest.FixtureRequest) -> Generator[None]:
    """Block .env loading so tests that forget mock_settings fail locally, not just in CI.

    Sets Settings.model_config['env_file'] = None before each test (except e2e).
    Tests that use mock_settings bypass Settings() entirely, so this is transparent.
    Tests that forget mock_settings will hit a validation error on required fields.
    """
    if "e2e" in request.keywords:
        yield
        return

    get_settings.cache_clear()
    original = Settings.model_config.get("env_file")
    Settings.model_config["env_file"] = None

    try:
        yield
    finally:
        Settings.model_config["env_file"] = original
        get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _no_real_truenas(request: pytest.FixtureRequest) -> Generator[None]:
    """TrueNAS tools talk JSON-RPC over a websocket, which respx cannot see. Outside e2e, every TrueNAS connection
    goes to a fake that refuses it, unless the test installs its own ``FakeTruenas``; the real connector is restored
    after each test."""
    if "e2e" in request.keywords:
        yield
        return

    from src.agent.tools import truenas_rpc
    from src.agent.tools.truenas_fake import FakeTruenas

    refusing = FakeTruenas(connect_error=ConnectionRefusedError(61, "tests never reach a real TrueNAS"))
    previous = truenas_rpc.set_connector(refusing.connect)
    try:
        yield
    finally:
        _ = truenas_rpc.set_connector(previous)


TEST_ACCOUNT_USERNAME = "tester"


@pytest.fixture(autouse=True)
def signed_in(request: pytest.FixtureRequest) -> Generator[None]:
    """Every API test runs as a signed-in account unless marked ``real_auth``.

    Overrides ``require_account`` and ``require_visitor`` (src/api/auth.py) on the app, which skips the session and
    Origin checks; the ``real_auth`` tests in ``tests/test_auth_api_integration.py`` and
    ``tests/test_demo_api_integration.py`` cover those.
    """
    if "real_auth" in request.keywords:
        yield
        return
    from datetime import UTC, datetime

    from src.api.auth import require_account, require_visitor
    from src.api.main import app
    from src.auth.store import Account

    account = Account(
        id=1, username=TEST_ACCOUNT_USERNAME, password_hash="", disabled=False, created_at=datetime.now(UTC)
    )
    app.dependency_overrides[require_account] = lambda: account
    app.dependency_overrides[require_visitor] = lambda: account
    yield
    app.dependency_overrides.pop(require_account, None)
    app.dependency_overrides.pop(require_visitor, None)


@pytest.fixture
def mock_settings() -> Generator[Any]:
    """Provide fake settings so tests don't need a .env file.

    Patches get_settings at every import site so cached references are overridden.
    """
    fake_settings = type(
        "FakeSettings",
        (),
        {
            "llm_provider": "openai",
            "openai_api_key": "sk-proj-test-fake",
            "openai_model": "gpt-4o-mini",
            "openai_base_url": "",
            "anthropic_api_key": "",
            "anthropic_model": "claude-sonnet-4-20250514",
            "claude_credentials_check_interval_s": 900.0,
            "extra_docs_dirs": "",
            # The lifespan's index check only reports in tests; it never embeds.
            "runbook_index_auto_rebuild": False,
            "runbook_index_check_interval_s": 0.0,
            "prometheus_url": "http://prometheus.test:9090",
            "grafana_url": "http://grafana.test:3000",
            "grafana_service_account_token": "glsa_test_fake",
            "proxmox_url": "https://proxmox.test:8006",
            "proxmox_api_token": "test@pam!test=fake-token",
            "proxmox_verify_ssl": False,
            "proxmox_ca_cert": "",
            "proxmox_node": "proxmox",
            "pbs_url": "https://pbs.test:8007",
            "pbs_api_token": "test@pbs!test=fake-token",
            "pbs_verify_ssl": False,
            "pbs_ca_cert": "",
            "pbs_node": "localhost",
            "pbs_default_datastore": "backups",
            "loki_url": "http://loki.test:3100",
            "truenas_url": "https://truenas.test",
            "truenas_api_key": "1-fake-truenas-api-key",
            "truenas_username": "sre-agent",
            "truenas_verify_ssl": False,
            "truenas_ca_cert": "",
            # SMTP / Email
            "smtp_host": "smtp.test.com",
            "smtp_port": 587,
            "smtp_username": "test@test.com",
            "smtp_password": "test-password",
            "report_recipient_email": "recipient@test.com",
            # Report schedule
            "report_schedule_cron": "",
            "report_lookback_days": 7,
            "report_cost_warn_usd": 50.0,
            "report_traffic_home_ips": "",
            "report_traffic_apps_page_host": "",
            "cloudflare_analytics_token": "",
            "cloudflare_account_id": "",
            "report_cloudflare_hosts": "",
            "report_power_entity": "sensor.tech_shelf_power",
            "report_upgrade_commands": "",
            # Conversation history
            "conversation_history_dir": "",
            # Accounts and login (off: tests sign in through the signed_in fixture or the real_auth marker)
            "auth_db_path": "",
            "auth_public_origins": "",
            "auth_cookie_secure": True,
            "auth_session_days": 30,
            "api_docs_enabled": False,
            # Public demo (off; tests/test_demo_*.py turn it on)
            "demo_enabled": False,
            "demo_fixture_url": "",
            "demo_anthropic_api_key": "",
            "demo_anthropic_base_url": "",
            "demo_model": "claude-sonnet-5-5",
            "demo_max_turns": 8,
            "demo_daily_per_address": 10,
            "demo_daily_total": 100,
            # Agent memory store
            "memory_db_path": "",
            # Request timeout
            "request_timeout_seconds": 120,
            # Documentation MCP server
            "documentation_mcp_url": "",
            "documentation_mcp_token": "",
            # User timezone (used by clock tool and prompt time fields)
            "user_timezone": "UTC",
            "log_level": "INFO",
            # Upgrade Advisor (disabled by default)
            "upgrade_advisor_config_path": "",
            "upgrade_advisor_db_path": "",
            "conversation_retention_days": 0,
            "upgrade_advisor_cron": "",
            "upgrade_advisor_min_age_hours": 72,
            "upgrade_advisor_batch_ttl_hours": 192,
            "upgrade_advisor_digest_weekday": "mon",
            "upgrade_advisor_public_base_url": "",
            "upgrade_advisor_verify_delay_seconds": 300,
            "upgrade_advisor_wud_username": "",
            "upgrade_advisor_wud_password": "",
            "cf_access_team_domain": "",
            "cf_access_aud": "",
            "upgrade_advisor_approver_emails": "",
            "upgrade_advisor_github_token": "",
            # Incident explainer (webhook disabled by default: empty token and DB path)
            "incident_webhook_token": "",
            "incident_db_path": "",
            "incident_model": "claude-sonnet-5-5",
            "incident_settle_seconds": 0.0,
            "gatus_url": "http://gatus.test:8080",
            "gatus_public_url": "https://status.example.com",
            "pushover_app_token": "a-fake-pushover-app-token",
            "pushover_user_key": "u-fake-pushover-user-key",
            # Image digest (off by default: an empty cron schedules nothing)
            "image_digest_cron": "",
            "cloudflare_export_cron": "",
            "image_digest_dashboard_url": "https://grafana.example.com/d/image-freshness",
            # Cloudflare Access check on /mcp (no AUD = nothing to verify against)
            "mcp_access_mode": "log",
            "mcp_cf_access_aud": "",
            "mcp_client_names": "",
        },
    )()
    patch_sites = [
        "src.config.get_settings",
        "src.agent.tools.prometheus.get_settings",
        "src.agent.tools.prometheus_targets.get_settings",
        "src.agent.tools.grafana_alerts.get_settings",
        "src.agent.tools.grafana_dashboards.get_settings",
        "src.agent.tools.proxmox.get_settings",
        "src.agent.tools.pbs.get_settings",
        "src.agent.tools.loki.get_settings",
        "src.agent.tools.truenas.get_settings",
        "src.agent.tools.truenas_rpc.get_settings",
        "src.agent.agent.get_settings",
        "src.agent.llm.get_settings",
        "src.agent.tools.disk_status.get_settings",
        "src.agent.tools.clock.get_settings",
        "src.agent.tools.conversations.get_settings",
        "src.agent.tools.upgrade_status.get_settings",
        "src.agent.tools.what_changed.get_settings",
        "src.agent.tools.service_health.get_settings",
        "src.agent.retrieval.embeddings.get_settings",
        "src.api.main.get_settings",
        "src.report.generator.get_settings",
        "src.report.traffic.get_settings",
        "src.report.cloudflare.get_settings",
        "src.report.cloudflare_export.get_settings",
        "src.report.storage.get_settings",
        "src.report.hardware.get_settings",
        "src.report.updates.get_settings",
        "src.report.email.get_settings",
        "src.report.scheduler.get_settings",
        "src.memory.store.get_settings",
        "src.memory.baselines.get_settings",
        "src.agent.mcp_tools.get_settings",
        "src.agent.sdk_agent.get_settings",
        "src.api.mcp_server.get_settings",
        "src.upgrades.config.get_settings",
        "src.upgrades.wud.get_settings",
        "src.upgrades.releases.get_settings",
        "src.upgrades.verify.get_settings",
        "src.upgrades.email.get_settings",
        "src.upgrades.job.get_settings",
        "src.upgrades.access.get_settings",
        "src.upgrades.deploy.get_settings",
        "src.api.upgrades.get_settings",
        "src.api.mcp_identity.get_settings",
        "src.api.mcp_access.get_settings",
        "src.api.incidents.get_settings",
        "src.incidents.evidence.get_settings",
        "src.incidents.verdict.get_settings",
        "src.incidents.pushover.get_settings",
        "src.incidents.job.get_settings",
        "src.incidents.__main__.get_settings",
        "src.digests.images.get_settings",
        "src.digests.job.get_settings",
        "src.api.auth.get_settings",
    ]

    def fake_get_settings() -> Any:
        """The fake settings, or their demo view inside a demo request, as the real get_settings does."""
        from src.config import demo_request, demo_view

        return demo_view(fake_settings) if demo_request.get() else fake_settings

    with ExitStack() as stack:
        for site in patch_sites:
            stack.enter_context(patch(site, new=fake_get_settings))
        yield fake_settings
