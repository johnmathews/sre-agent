"""Run every demo tool against a running fixture homelab, as a demo request would, and print what each answers.

    docker compose -f demo/docker-compose.yml up -d --build --wait
    docker compose -f demo/docker-compose.yml --profile check run --rm --build check

The demo network is internal and publishes no port, so the script runs inside it, with
DEMO_FIXTURE_URL=http://fixture:8090 set by the compose file.

Settings come only from this script (never from .env): the production fields get unusable placeholders, so a
request that escaped the demo view would fail. The outbound guard is installed as in the server. Exits non-zero
when a tool raises, answers with an error, or a tool in DEMO_TOOLS has no case here.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any

CASES: dict[str, list[dict[str, Any]]] = {
    "get_current_time": [{}],
    "prometheus_search_metrics": [{"search_term": "container"}],
    "prometheus_instant_query": [
        {"query": 'sum by (hostname) (rate(node_cpu_seconds_total{mode!="idle"}[5m]))'},
        {"query": "topk(3, pve_memory_usage_bytes / pve_memory_size_bytes)"},
    ],
    "prometheus_range_query": [{"query": 'pve_memory_usage_bytes{name="immich"}', "start": "1h"}],
    "scrape_targets": [{}, {"only_down": True}],
    "container_status": [{}, {"name": "immich-server"}],
    "grafana_get_alerts": [{}],
    "grafana_get_alert_rules": [{}],
    "grafana_search_dashboards": [{"query": "home"}],
    "grafana_get_dashboard": [{"dashboard": "containers"}, {"dashboard": "Home Server"}],
    "service_health": [{"name": "immich"}, {"name": "jellyfin"}],
    "proxmox_list_guests": [{}],
    "proxmox_get_guest_config": [{"name": "immich"}, {"vmid": 101}],
    "proxmox_node_status": [{}],
    "proxmox_list_tasks": [{"errors_only": True}],
    "hdd_power_status": [{}, {"pool": "backup", "duration": "3d"}],
    "loki_query_logs": [{"query": '{service_name="immich-server", detected_level=~"error|warn"}', "start": "6h"}],
    "loki_metric_query": [{"query": 'sum by (service_name) (count_over_time({detected_level="error"}[6h]))'}],
    "loki_list_label_values": [{"label": "service_name"}],
    "loki_correlate_changes": [{"reference_time": "now", "window_minutes": 240, "hostname": "immich"}],
    "pbs_datastore_status": [{}],
    "pbs_list_backups": [{}],
    "pbs_list_tasks": [{"errors_only": True}],
}

# An answer starting with one of these is a failure, not data.
FAILURE_MARKERS = ("error", "failed", "unavailable", "cannot", "could not", "no ", "invalid")


def _settings_env(fixture: str) -> None:
    os.environ.update(
        {
            "LLM_PROVIDER": "anthropic",
            "PROMETHEUS_URL": "http://production-prometheus.invalid",
            "GRAFANA_URL": "http://production-grafana.invalid",
            "GRAFANA_SERVICE_ACCOUNT_TOKEN": "not-a-token",
            "DEMO_ENABLED": "true",
            "DEMO_FIXTURE_URL": fixture,
            "DEMO_ANTHROPIC_API_KEY": "not-a-key",
            "ANTHROPIC_API_KEY": "not-a-production-key",
        }
    )


sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # import src from the repo or the image


async def main() -> int:
    fixture = os.environ.get("DEMO_FIXTURE_URL", "")
    if not fixture:
        print("Set DEMO_FIXTURE_URL, e.g. http://fixture:8090", file=sys.stderr)
        return 2
    _settings_env(fixture)
    from src.config import Settings, demo_context

    Settings.model_config["env_file"] = None  # never read the developer's .env

    from src.agent.demo import DEMO_TOOLS, install_egress_guard
    from src.agent.tool_registry import TOOL_SPECS, run_tool

    install_egress_guard()
    missing = sorted(DEMO_TOOLS - set(CASES))
    if missing:
        print(f"No case for: {', '.join(missing)}", file=sys.stderr)
        return 1
    specs = {spec.name: spec for spec in TOOL_SPECS}
    failures: list[str] = []
    for name in sorted(DEMO_TOOLS):
        for arguments in CASES[name]:
            label = f"{name}({', '.join(f'{k}={v!r}' for k, v in arguments.items())})"
            try:
                with demo_context():
                    answer = await run_tool(specs[name], arguments)
            except Exception as exc:  # noqa: BLE001 - every failure is reported, then the run fails
                failures.append(f"{label}: raised {type(exc).__name__}: {exc}")
                continue
            print(f"=== {label}\n{answer}\n")
            if answer.strip().lower().startswith(FAILURE_MARKERS):
                failures.append(f"{label}: {answer.splitlines()[0]}")
    for failure in failures:
        print(f"FAIL {failure}", file=sys.stderr)
    print(f"{'FAILED' if failures else 'OK'}: {len(failures)} failure(s)", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
