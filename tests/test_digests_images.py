"""Unit tests for reading the three image rules' firing instances out of a Grafana rules API response."""

import logging
from pathlib import Path
from typing import Any

import pytest

from src.digests import images
from src.digests.images import ImageItem, parse_firing
from tests.digests_helpers import allowlist_yaml, nanoclaw, normal, rules_payload, stale, update


def test_only_firing_instances_of_the_three_rules() -> None:
    other = {
        "name": "Disk almost full",
        "uid": "zzz",
        "state": "firing",
        "alerts": [{"labels": {"alertname": "Disk almost full"}, "state": "Alerting"}],
    }
    payload = rules_payload(
        stale_alerts=[stale("iperf3", 31), normal("grafana")],
        update_alerts=[update("jellyfin"), update("immich_server", state="Normal")],
        nanoclaw_alerts=[nanoclaw()],
        extra_rules=[other],
    )
    firing = parse_firing(payload, advised=frozenset())
    assert [(i.kind, i.container) for i in firing.items] == [
        ("stale", "iperf3"),
        ("update", "jellyfin"),
        ("nanoclaw", None),
    ]
    assert firing.missing_rules == []


def test_days_behind_come_from_the_summary() -> None:
    firing = parse_firing(rules_payload(stale_alerts=[stale("portainer", 63)]), advised=frozenset())
    assert firing.items[0].days_behind == 63
    assert firing.items[0].host == "infra vm"
    assert firing.items[0].image == "example/portainer:latest"


def test_summary_without_days_leaves_days_unknown() -> None:
    alert = stale("portainer", 63)
    alert["annotations"] = {}
    firing = parse_firing(rules_payload(stale_alerts=[alert]), advised=frozenset())
    assert firing.items[0].days_behind is None


def test_identity_labels_leave_out_grafana_internals() -> None:
    firing = parse_firing(rules_payload(update_alerts=[update("jellyfin")]), advised=frozenset())
    keys = dict(firing.items[0].labels)
    assert "container_name" in keys
    assert not any(k.startswith("__") for k in keys)
    assert "grafana_folder" not in keys


def test_nanoclaw_versions() -> None:
    item = parse_firing(rules_payload(nanoclaw_alerts=[nanoclaw()]), advised=frozenset()).items[0]
    assert (item.installed, item.latest) == ("2026.10.0", "2026.11.0")


def test_advised_containers_are_left_out() -> None:
    payload = rules_payload(
        stale_alerts=[stale("navidrome", 40), stale("iperf3", 31)],
        update_alerts=[update("open-webui"), update("jellyfin")],
    )
    firing = parse_firing(payload, advised=frozenset({"open-webui", "navidrome"}))
    assert [i.container for i in firing.items] == ["iperf3", "jellyfin"]
    assert firing.left_out == ["navidrome", "open-webui"]


def test_rules_matched_by_name_when_grafana_gives_no_uid() -> None:
    payload = rules_payload(stale_alerts=[stale("iperf3", 31)], nanoclaw_alerts=[nanoclaw()], with_uids=False)
    firing = parse_firing(payload, advised=frozenset())
    assert [i.kind for i in firing.items] == ["stale", "nanoclaw"]
    assert firing.missing_rules == []


def test_a_rule_missing_from_grafana_is_reported() -> None:
    payload = rules_payload(stale_alerts=[stale("iperf3", 31)])
    payload["data"]["groups"].pop()  # the NanoClaw group
    firing = parse_firing(payload, advised=frozenset())
    assert firing.missing_rules == ["NanoClaw update available"]


def test_a_response_without_groups_is_refused() -> None:
    with pytest.raises(images.GrafanaShapeError):
        parse_firing({"status": "error"}, advised=frozenset())


def test_item_is_hashable_and_ordered_labels() -> None:
    item = parse_firing(rules_payload(stale_alerts=[stale("iperf3", 31)]), advised=frozenset()).items[0]
    assert isinstance(item, ImageItem)
    assert list(item.labels) == sorted(item.labels)
    assert {item}


def test_advised_containers_read_from_the_allowlist(mock_settings: Any, tmp_path: Path) -> None:
    allow = tmp_path / "allow.yml"
    allow.write_text(allowlist_yaml("open-webui", "navidrome"))
    mock_settings.upgrade_advisor_config_path = str(allow)
    assert images.advised_containers() == frozenset({"open-webui", "navidrome"})


def test_unreadable_allowlist_filters_nothing_and_warns(
    mock_settings: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    mock_settings.upgrade_advisor_config_path = str(tmp_path / "missing.yml")
    with caplog.at_level(logging.WARNING, logger="src.digests.images"):
        assert images.advised_containers() == frozenset()
    assert "allowlist" in caplog.text


def test_no_allowlist_configured_filters_nothing_and_warns(
    mock_settings: Any, caplog: pytest.LogCaptureFixture
) -> None:
    mock_settings.upgrade_advisor_config_path = ""
    with caplog.at_level(logging.WARNING, logger="src.digests.images"):
        assert images.advised_containers() == frozenset()
    assert "UPGRADE_ADVISOR_CONFIG_PATH" in caplog.text
