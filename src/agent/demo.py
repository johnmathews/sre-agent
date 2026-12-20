"""The public demo: anonymous visitors, made-up data only (ADR-0008, ADR-0009, docs/demo.md).

The demo runs inside the production process, so "made-up data only" rests on code, in layers:

1. The demo agent is its own SDK agent: the demo's key, base URL and model, a low turn limit, and a tool server offering
   only ``DEMO_TOOLS``, whose handlers always run inside ``demo_context``. Its claude CLI child gets no built-in
   tool, no settings sources, an empty home and working directory, an empty config directory (no production
   login to fall back to), and an environment with every inherited variable blanked but a few harmless ones
   (``demo_cli_env``, applied again on every call).
2. Inside ``demo_context``, ``get_settings`` answers with ``demo_view``: every backend on the fixture server,
   placeholder tokens, history, memory and the documentation MCP off.
3. The outbound guard: an HTTP request made inside ``demo_context`` to any host but the fixture server raises
   ``DemoEgressRefusedError`` before it is sent, on every hop, redirects included.

Tools that reach out by anything but HTTP to ``get_settings`` URLs, or that hold the owner's own data, are in
``DEMO_REFUSED`` and never offered to the demo.
"""

import logging
import os
import tempfile
from typing import Any

import httpx

import src.config as config
from src.config import Settings, demo_context, demo_request, demo_view

logger = logging.getLogger(__name__)

__all__ = [
    "DEMO_REFUSED",
    "DEMO_TOOLS",
    "DemoEgressRefusedError",
    "build_demo_agent",
    "demo_cli_env",
    "demo_context",
    "install_egress_guard",
]

# Tools the demo offers: each reads only the URLs and tokens in get_settings() at call time
# (tests/test_demo_isolation.py).
DEMO_TOOLS: frozenset[str] = frozenset(
    {
        "get_current_time",
        "prometheus_search_metrics",
        "prometheus_instant_query",
        "prometheus_range_query",
        "scrape_targets",
        "container_status",
        "grafana_get_alerts",
        "grafana_get_alert_rules",
        "grafana_get_dashboard",
        "grafana_search_dashboards",
        "service_health",
        "proxmox_list_guests",
        "proxmox_get_guest_config",
        "proxmox_node_status",
        "proxmox_list_tasks",
        "hdd_power_status",
        "loki_query_logs",
        "loki_metric_query",
        "loki_list_label_values",
        "loki_correlate_changes",
        "pbs_datastore_status",
        "pbs_list_backups",
        "pbs_list_tasks",
    }
)

# Tools the demo never gets, and why.
DEMO_REFUSED: dict[str, str] = {
    "upgrade_status": "the Upgrade Advisor stays owner-only, and it reads a local database",
    "what_changed": "it reads the Upgrade Advisor's local database, which stays owner-only",
    "truenas_pool_status": "TrueNAS tools send their key over https only; the fixture server is http until W12b",
    "truenas_list_shares": "TrueNAS tools send their key over https only; the fixture server is http until W12b",
    "truenas_snapshots": "TrueNAS tools send their key over https only; the fixture server is http until W12b",
    "truenas_system_status": "TrueNAS tools send their key over https only; the fixture server is http until W12b",
    "truenas_apps": "TrueNAS tools send their key over https only; the fixture server is http until W12b",
    "runbook_search": "a local vector store, embedded through a third-party API on production's key",
    "memory_search_incidents": "memory is the owner's",
    "memory_record_incident": "memory is the owner's",
    "memory_get_previous_report": "memory is the owner's",
    "memory_check_baseline": "memory is the owner's",
    "sre_agent_list_conversations": "every account's conversations (MCP only)",
    "sre_agent_get_conversation": "every account's conversations (MCP only)",
}


class DemoEgressRefusedError(RuntimeError):
    """A demo request tried to reach a host other than the fixture server."""


# Inherited variables the demo's CLI child keeps: none of them carries a secret.
_SAFE_ENV: frozenset[str] = frozenset({"PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "TERM"})

DEMO_FAILURE_MESSAGE = "The demo could not answer this question. Try another one."
DEMO_STATUS_MESSAGE = "Working on it..."


def demo_cli_env(own: dict[str, str]) -> dict[str, str]:
    """The environment for the demo's CLI child: every inherited variable outside ``_SAFE_ENV`` blanked, then ``own``.

    The SDK starts the CLI with ``os.environ`` overlaid by ``options.env``, and cannot drop a variable, only
    override it; so each one is overridden with an empty value. Called on every demo call, for variables set
    after startup.
    """
    return {**{name: "" for name in os.environ if name not in _SAFE_ENV}, **own}


def _check_egress(url: httpx.URL) -> None:
    if not demo_request.get():
        return
    fixture = config.get_settings().demo_fixture_url
    allowed = httpx.URL(fixture) if fixture else None
    if allowed is None or (url.scheme, url.host, url.port) != (allowed.scheme, allowed.host, allowed.port):
        logger.error("Demo request refused an outbound call to %s://%s (not the fixture server)", url.scheme, url.host)
        raise DemoEgressRefusedError("The demo may only reach its fixture server")  # the host is in the log only


_installed = False


def install_egress_guard() -> None:
    """Check every request httpx sends (async and sync) against the demo's fixture host. Idempotent; at startup.

    The check wraps ``_send_single_request``, which each hop goes through, redirects included, whatever the
    transport. Wrapping ``send`` would check only the first hop.
    """
    global _installed
    if _installed:
        return
    async_single = httpx.AsyncClient._send_single_request  # pyright: ignore[reportPrivateUsage]
    sync_single = httpx.Client._send_single_request  # pyright: ignore[reportPrivateUsage]

    async def guarded_async(self: httpx.AsyncClient, request: httpx.Request) -> httpx.Response:
        _check_egress(request.url)
        return await async_single(self, request)

    def guarded_sync(self: httpx.Client, request: httpx.Request) -> httpx.Response:
        _check_egress(request.url)
        return sync_single(self, request)

    httpx.AsyncClient._send_single_request = guarded_async  # type: ignore[method-assign]
    httpx.Client._send_single_request = guarded_sync  # type: ignore[method-assign]
    _installed = True


def build_demo_agent(settings: Settings) -> Any:
    """The demo's SDK agent, or None (with an ERROR) when the demo is on but its key, model or fixture URL is unset."""
    if not settings.demo_enabled:
        return None
    missing = [
        name.upper()
        for name in ("demo_fixture_url", "demo_anthropic_api_key", "demo_model")
        if not getattr(settings, name, "")
    ]
    if missing:
        logger.error("Demo unavailable: %s not set; demo questions answer 503", ", ".join(missing))
        return None
    from src.agent.agent import SREAgent
    from src.agent.sdk_agent import build_sdk_options

    install_egress_guard()
    with demo_context():  # the system prompt and tool server are built from the demo view
        view = demo_view(settings)
        options = build_sdk_options(view, model_override=view.demo_model, exclude=frozenset(DEMO_REFUSED), demo=True)
    home = tempfile.mkdtemp(prefix="sre-demo-home-")
    options.cwd = home
    # No built-in tool and no user or project settings: isolated_options sets tools=[] and setting_sources=[] on
    # every options object, and every request rebuilds the options through it (src/agent/sdk_isolation.py).
    options.env = demo_cli_env(
        {
            **options.env,
            "ANTHROPIC_API_KEY": view.demo_anthropic_api_key,
            # The demo's own base URL (the LLM gateway), or blank for Anthropic's: never one the process inherited.
            "ANTHROPIC_BASE_URL": view.demo_anthropic_base_url,
            "ANTHROPIC_AUTH_TOKEN": "",
            "CLAUDE_CODE_OAUTH_TOKEN": "",
            "HOME": home,
            # An empty config directory: the CLI finds no stored login, so a bad or spent key fails, never falls back.
            "CLAUDE_CONFIG_DIR": tempfile.mkdtemp(prefix="sre-demo-claude-"),
        }
    )
    logger.info(
        "Demo agent ready: model=%s, max_turns=%d, %d tools", view.demo_model, view.demo_max_turns, len(DEMO_TOOLS)
    )
    return SREAgent(provider="anthropic", sdk_options=options)
