"""Unit tests for container_status: pure record building and formatting (no IO)."""

from datetime import UTC, datetime

import httpx
import pytest
from pydantic import ValidationError

from src.agent.tools.containers import (
    MAX_CONTAINERS_SHOWN,
    ContainerRecord,
    ContainerReport,
    ContainerStatusInput,
    ExporterStatus,
    Sample,
    build_report,
    format_report,
    guest_query,
)

NOW = datetime(2026, 11, 11, 12, 0, 0, tzinfo=UTC)
NOW_TS = NOW.timestamp()


def _exporter_labels(host: str, name: str, image: str = "example/app:1") -> dict[str, str]:
    """Labels as Prometheus stores them: the exporter's host in hostname, the container's in exported_hostname."""
    return {
        "job": "container-status",
        "instance": "192.0.2.10:8081",
        "hostname": "infra",
        "exported_hostname": host,
        "container_name": name,
        "image": image,
    }


def _results(**overrides: list[Sample] | BaseException) -> dict[str, list[Sample] | BaseException]:
    base: dict[str, list[Sample] | BaseException] = {
        "state": [],
        "health": [],
        "restarts": [],
        "restarts_in_window": [],
        "outdated": [],
        "image_info": [],
        "start_time": [],
        "exporter_up": [({"job": "container-status", "instance": "192.0.2.10:8081"}, 1.0)],
        "last_collection": [({"job": "container-status"}, NOW_TS - 20)],
    }
    base.update(overrides)
    return base


def _record(name: str, host: str = "media vm", **kwargs: object) -> ContainerRecord:
    fields: dict[str, object] = {"host": host, "name": name, "image": "example/app:1", "state": "running"}
    fields.update(kwargs)
    return ContainerRecord(**fields)  # type: ignore[arg-type]


class TestInput:
    def test_host_pattern_rejects_quotes(self) -> None:
        with pytest.raises(ValidationError):
            ContainerStatusInput(host='media"} or vector(1)')

    def test_host_length_capped(self) -> None:
        with pytest.raises(ValidationError):
            ContainerStatusInput(host="a" * 65)

    def test_name_length_capped(self) -> None:
        with pytest.raises(ValidationError):
            ContainerStatusInput(name="a" * 129)

    @pytest.mark.parametrize("name", ["mine\ncraft", "mine\tcraft", "mine\x00craft"])
    def test_name_rejects_control_characters(self, name: str) -> None:
        with pytest.raises(ValidationError):
            ContainerStatusInput(name=name)

    def test_defaults(self) -> None:
        model = ContainerStatusInput()
        assert model.host is None and model.name is None and model.only_problems is False


class TestProblems:
    def test_running_healthy_has_no_problems(self) -> None:
        assert _record("app", health="healthy", restarts_in_window=0, outdated=False).problems == []

    def test_each_problem_named(self) -> None:
        record = _record("app", state="exited", health="unhealthy", restarts_in_window=2, outdated=True)
        assert record.problems == ["not running", "unhealthy", "2 restarts in 24h", "outdated image"]


class TestBuildReport:
    def test_state_values_mapped(self) -> None:
        state = [
            (_exporter_labels("media vm", "a"), 0.0),
            (_exporter_labels("media vm", "b"), 1.0),
            (_exporter_labels("media vm", "c"), 4.0),
            (_exporter_labels("media vm", "d"), 5.0),
            (_exporter_labels("media vm", "e"), 9.0),
        ]
        report = build_report(_results(state=state), host=None, name=None, now=NOW)
        assert {r.name: r.state for r in report.containers} == {
            "a": "exited",
            "b": "running",
            "c": "restarting",
            "d": "dead",
            "e": "unknown",
        }

    def test_name_filter_is_case_insensitive_substring(self) -> None:
        state = [
            (_exporter_labels("media vm", "Jellyfin"), 1.0),
            (_exporter_labels("media vm", "jellyfin-vue"), 1.0),
            (_exporter_labels("media vm", "sonarr"), 1.0),
        ]
        report = build_report(_results(state=state), host=None, name="JELLY", now=NOW)
        assert sorted(r.name for r in report.containers) == ["Jellyfin", "jellyfin-vue"]

    def test_problems_sorted_first(self) -> None:
        state = [
            (_exporter_labels("media vm", "aaa"), 1.0),
            (_exporter_labels("media vm", "zzz"), 0.0),
        ]
        report = build_report(_results(state=state), host=None, name=None, now=NOW)
        assert [r.name for r in report.containers] == ["zzz", "aaa"]

    def test_falls_back_to_hostname_without_exported_hostname(self) -> None:
        labels = {"job": "container-status", "hostname": "media", "container_name": "app", "image": "x"}
        report = build_report(_results(state=[(labels, 1.0)]), host="media vm", name=None, now=NOW)
        assert [r.host for r in report.containers] == ["media"]

    def test_image_info_versions_attached(self) -> None:
        state = [(_exporter_labels("media vm", "app"), 1.0)]
        info = [
            (
                {
                    **_exporter_labels("media vm", "app"),
                    "status": "outdated",
                    "current_version": "1.0",
                    "available_version": "1.1",
                },
                1.0,
            )
        ]
        outdated = [(_exporter_labels("media vm", "app"), 1.0)]
        report = build_report(_results(state=state, image_info=info, outdated=outdated), None, None, NOW)
        record = report.containers[0]
        assert (record.current_version, record.available_version, record.outdated) == ("1.0", "1.1", True)

    def test_state_failure_reported_not_raised(self) -> None:
        report = build_report(_results(state=ValueError("not JSON")), host=None, name=None, now=NOW)
        assert report.containers == []
        assert "state" in report.unavailable
        assert not report.state_available

    def test_exporter_fresh(self) -> None:
        exporter = build_report(_results(), None, None, NOW).exporter
        assert exporter.stale is False

    def test_exporter_old_collection_is_stale(self) -> None:
        results = _results(last_collection=[({"job": "container-status"}, NOW_TS - 900)])
        exporter = build_report(results, None, None, NOW).exporter
        assert exporter.stale is True
        assert "15m ago" in " ".join(exporter.reasons)

    def test_exporter_missing_up_series_is_stale(self) -> None:
        exporter = build_report(_results(exporter_up=[]), None, None, NOW).exporter
        assert exporter.stale is True


class TestFormat:
    def test_cap_says_n_of_m(self) -> None:
        records = [_record(f"app{i:03d}") for i in range(MAX_CONTAINERS_SHOWN + 30)]
        report = ContainerReport(
            containers=records,
            known_hosts=["media vm"],
            unknown_host=False,
            unavailable={},
            exporter=ExporterStatus(up=1.0, last_collection=NOW_TS - 20, stale=False, reasons=[]),
        )
        text = format_report(report, only_problems=False, now=NOW)
        assert f"showing {MAX_CONTAINERS_SHOWN} of {MAX_CONTAINERS_SHOWN + 30}" in text
        assert "app149" in text
        assert "app150" not in text

    def test_line_shows_state_restarts_start_and_image(self) -> None:
        record = _record(
            "app",
            health="healthy",
            restart_count=3,
            restarts_in_window=0,
            started_at=NOW_TS - 7200,
            current_version="1.0",
        )
        report = ContainerReport([record], ["media vm"], False, {}, ExporterStatus(1.0, NOW_TS, False, []))
        text = format_report(report, only_problems=False, now=NOW)
        assert "media vm/app: running, healthy, restarts 3, started 2026-11-11 10:00:00Z (2h ago)" in text
        assert "image example/app:1 (1.0)" in text
        assert "PROBLEM" not in text

    def test_problem_line_prefixed_with_reasons(self) -> None:
        record = _record("app", state="exited", outdated=True, current_version="1.0", available_version="1.1")
        report = ContainerReport([record], ["media vm"], False, {}, ExporterStatus(1.0, NOW_TS, False, []))
        text = format_report(report, only_problems=False, now=NOW)
        assert "PROBLEM (not running, outdated image) media vm/app: exited" in text
        assert "1.0 -> 1.1 available" in text


def _empty_report(name: str | None = "minecraft", host: str | None = None, **kwargs: object) -> ContainerReport:
    fields: dict[str, object] = {
        "containers": [],
        "known_hosts": ["infra vm", "media vm"],
        "unknown_host": False,
        "unavailable": {},
        "exporter": ExporterStatus(1.0, NOW_TS - 20, False, []),
        "host_filter": host,
        "name_filter": name,
    }
    fields.update(kwargs)
    return ContainerReport(**fields)  # type: ignore[arg-type]


def _guest(name: str, ident: str = "lxc/118", **extra: str) -> Sample:
    return ({"id": ident, "name": name, "node": "proxmox", "type": ident.split("/")[0], **extra}, 1.0)


class TestGuestLookup:
    def test_query_is_case_insensitive_substring(self) -> None:
        assert guest_query("minecraft") == 'pve_guest_info{name=~"(?i).*minecraft.*"}'

    def test_query_escapes_regex_and_quotes(self) -> None:
        assert guest_query('mc.server(1)"') == r'pve_guest_info{name=~"(?i).*mc\\.server\\(1\\)\".*"}'

    def test_needs_lookup_only_on_an_empty_name_match(self) -> None:
        assert _empty_report().needs_guest_lookup is True
        assert _empty_report(host="media").needs_guest_lookup is True
        assert _empty_report(name=None).needs_guest_lookup is False
        assert _empty_report(containers=[_record("minecraft")]).needs_guest_lookup is False
        assert _empty_report(unknown_host=True, host="nope").needs_guest_lookup is False
        assert _empty_report(known_hosts=[]).needs_guest_lookup is False  # no exporter data: coverage unknown
        assert _empty_report(host="media", name_elsewhere=["infra vm"]).needs_guest_lookup is False

    def test_build_report_lists_hosts_where_the_name_matches_outside_the_host_filter(self) -> None:
        state = [(_exporter_labels("infra vm", "grafana"), 1.0), (_exporter_labels("media vm", "jellyfin"), 1.0)]
        report = build_report(_results(state=state), "media", "graf", NOW)
        assert report.containers == []
        assert report.name_elsewhere == ["infra vm"]
        assert build_report(_results(state=state), None, "graf", NOW).name_elsewhere == []

    def test_without_lookup_result_the_old_output_stands(self) -> None:
        lines = format_report(_empty_report(), only_problems=False, now=NOW).splitlines()
        assert lines[0] == "No containers match name 'minecraft'."
        assert lines[1].startswith("Exporter: up")

    def test_guest_on_a_covered_host_points_to_the_host_filter(self) -> None:
        text = format_report(_empty_report(name="media"), False, NOW, guests=[_guest("media", "qemu/101")])
        assert (
            "Proxmox guest 'media' (qemu 101 on node proxmox) is the covered host 'media vm'; "
            "filter with host='media vm' to list its containers."
        ) in text
        assert "not among the hosts container_status reports" not in text
        assert "Covered hosts: infra vm, media vm." in text

    def test_several_guests_named_on_one_line(self) -> None:
        guests = [_guest("minecraft-test", "lxc/119"), _guest("minecraft", "lxc/118"), _guest("minecraft", "lxc/118")]
        text = format_report(_empty_report(name="mine"), False, NOW, guests=guests)
        assert (
            "Proxmox guests 'minecraft' (lxc 118 on node proxmox), 'minecraft-test' (lxc 119 on node proxmox) "
            "exist but are not among the hosts container_status reports "
            "(only hosts with a running Portainer agent report)."
        ) in text

    def test_guest_list_capped(self) -> None:
        guests = [_guest(f"game{i:02d}", f"lxc/{200 + i}") for i in range(13)]
        text = format_report(_empty_report(name="game"), False, NOW, guests=guests)
        assert "'game09'" in text
        assert "'game10'" not in text
        assert "(3 more Proxmox guests match; see proxmox_list_guests.)" in text

    def test_guest_tags_are_shown(self) -> None:
        guest = ({"name": "minecraft", "id": "lxc/118", "node": "proxmox", "tags": "docker;games"}, 1.0)
        text = format_report(_empty_report(), False, NOW, guests=[guest])
        assert "Proxmox guest 'minecraft' (lxc 118 on node proxmox, tags docker, games) exists but" in text

    def test_guest_with_only_a_name_label(self) -> None:
        text = format_report(_empty_report(), False, NOW, guests=[({"name": "minecraft"}, 1.0)])
        assert "Proxmox guest 'minecraft' exists but is not among the hosts container_status reports" in text

    def test_lookup_failure_line(self) -> None:
        failure = httpx.ConnectError("Connection refused")
        lines = format_report(_empty_report(), False, NOW, guests=failure).splitlines()
        assert lines[1] == "Proxmox guest lookup failed: cannot connect to Prometheus: Connection refused"
        assert lines[2] == "Covered hosts: infra vm, media vm."
