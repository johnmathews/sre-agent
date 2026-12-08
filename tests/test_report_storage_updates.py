"""The weekly report's Data storage and Image updates sections (John's feedback, 2026-12-08).

Collectors (``src/report/storage.py``, ``src/report/updates.py``) with their sources faked, then the view and both
renderings, then the "needs you" rules that read them.
"""

import html
import re
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.agent.tools.truenas_rpc import TruenasError
from src.config import parse_upgrade_commands
from src.report import storage as storage_mod
from src.report import updates as updates_mod
from src.report.generator import _needs_you_input, rule_based_needs_you
from src.report.render import render_html, render_text, update_kind
from src.report.storage import DiskUsage, StorageData, collect_storage, nas_disks, proxmox_disks
from src.report.updates import ImageUpdate, ImageUpdatesData, collect_image_updates
from tests.test_report import board, empty_data, fixture_20261201, section, view_of

GB = 10**9

POOLS = [
    {"name": "swift", "size": 953 * GB, "allocated": 9 * GB},
    {"name": "tank", "size": 16_100 * GB, "allocated": 9_200 * GB},
    {"name": "backup", "size": 16_000 * GB, "allocated": 4_900 * GB},
    {"name": "broken", "size": 0, "allocated": 0},
    "not a pool",
]
STORAGES = [
    {"storage": "local-zfs", "type": "zfspool", "total": 467 * GB, "used": 345 * GB, "active": 1, "shared": 0},
    {"storage": "local", "type": "dir", "total": 123 * GB, "used": 10 * GB, "active": 1, "shared": 0},
    {"storage": "pbs", "type": "pbs", "total": 983 * GB, "used": 497 * GB, "active": 1, "shared": 1},
    {"storage": "nfs-thin", "type": "lvmthin", "total": 100 * GB, "used": 1 * GB, "active": 1, "shared": 1},
    {"storage": "off", "type": "lvm", "total": 100 * GB, "used": 1 * GB, "active": 0, "shared": 0},
]


def _disk(name: str, where: str, used: int, total: int) -> DiskUsage:
    return DiskUsage(
        name=name, where=where, used_bytes=used, total_bytes=total, usage_percent=round(used / total * 100, 1)
    )


def _storage(*disks: DiskUsage, missing: list[str] | None = None) -> StorageData:
    data = StorageData(disks=list(disks))
    if missing:
        data["missing"] = missing
    return data


def _update(container: str, host: str, current: str = "1.0", available: str = "1.1", **kw: Any) -> ImageUpdate:
    return ImageUpdate(
        container=container, host=host, current=current, available=available,
        advisor=kw.get("advisor"), reason=kw.get("reason", ""), command=kw.get("command"),
    )  # fmt: skip


UPDATES = ImageUpdatesData(
    updates=[
        _update("onecli-postgres-1", "agent lxc", "?", "?"),
        _update("dozzle", "infra vm", "v11.5.0", "v11.6.1", advisor="hold", reason="too new"),
        _update("portainer", "infra vm"),
        _update("prowlarr", "media vm", "2.6.5.5623-ls165", "3.1.0.5799-ls171", command="make media-stack-upgrade"),
        _update("sonarr", "media vm", "4.0.20.3014-ls1", "4.0.20.3014-ls8", command="make media-stack-upgrade"),
        _update("<x>", "media vm"),
    ],
    advisor_ok=True,
)


# ---------------------------------------------------------------------------
# Collectors
# ---------------------------------------------------------------------------


class TestDiskRows:
    def test_nas_pools_largest_first_skipping_empty_ones(self) -> None:
        assert [(d["name"], d["where"], d["usage_percent"]) for d in nas_disks(POOLS)] == [
            ("tank", "NAS", 57.1),
            ("backup", "NAS", 30.6),
            ("swift", "NAS", 0.9),
        ]
        assert nas_disks(None) == []

    def test_proxmox_keeps_active_local_guest_storage_only(self) -> None:
        # Not the dir storage on the same pool, not PBS (its own line), not shared or inactive storage.
        assert [(d["name"], d["usage_percent"]) for d in proxmox_disks(STORAGES)] == [("local-zfs", 73.9)]
        assert proxmox_disks({"not": "a list"}) == []

    def test_flags_as_json_booleans(self) -> None:
        rows = [
            {"storage": "on", "type": "zfspool", "total": 10, "used": 1, "active": True, "shared": False},
            {"storage": "off", "type": "zfspool", "total": 10, "used": 1, "active": False, "shared": False},
            {"storage": "net", "type": "zfspool", "total": 10, "used": 1, "active": True, "shared": True},
        ]
        assert [d["name"] for d in proxmox_disks(rows)] == ["on"]

    def test_odd_numbers_count_as_zero(self) -> None:
        rows = [{"storage": "s", "type": "zfspool", "total": "100", "used": True, "active": 1, "shared": 0}]
        assert proxmox_disks(rows) == [_disk("s", "Proxmox", 0, 100)]
        assert proxmox_disks([{"storage": "s", "type": "zfspool", "total": "lots"}]) == []


def _truenas(answer: object) -> Any:
    @asynccontextmanager
    async def session() -> AsyncIterator[Any]:
        client = MagicMock()
        if isinstance(answer, BaseException):
            client.call = AsyncMock(side_effect=answer)
        else:
            client.call = AsyncMock(return_value=answer)
        yield client

    return session


class TestCollectStorage:
    async def test_both_sources(self, mock_settings: Any) -> None:
        with (
            patch.object(storage_mod, "truenas_session", _truenas(POOLS)),
            patch.object(storage_mod, "_pve_get", AsyncMock(return_value={"data": STORAGES})) as pve,
        ):
            data = await collect_storage()
        assert data is not None
        assert [d["name"] for d in data["disks"]] == ["tank", "backup", "swift", "local-zfs"]
        assert "missing" not in data
        pve.assert_awaited_once_with(f"/nodes/{mock_settings.proxmox_node}/storage")

    @pytest.mark.parametrize("error", [TruenasError("login failed"), OSError("refused"), RuntimeError("bug")])
    async def test_one_source_failing_keeps_the_other(self, mock_settings: Any, error: BaseException) -> None:
        with (
            patch.object(storage_mod, "truenas_session", _truenas(error)),
            patch.object(storage_mod, "_pve_get", AsyncMock(return_value={"data": STORAGES})),
        ):
            data = await collect_storage()
        assert data == _storage(_disk("local-zfs", "Proxmox", 345 * GB, 467 * GB), missing=["NAS"])

    async def test_none_when_nothing_answers(self, mock_settings: Any) -> None:
        down = httpx.ConnectError("down")
        with (
            patch.object(storage_mod, "truenas_session", _truenas(TruenasError("down"))),
            patch.object(storage_mod, "_pve_get", AsyncMock(side_effect=down)),
        ):
            assert await collect_storage() is None

    async def test_none_when_not_configured(self, mock_settings: Any) -> None:
        mock_settings.truenas_url = ""
        mock_settings.proxmox_url = ""
        assert await collect_storage() is None


def _series(container: str, host: str, value: str = "1", **labels: str) -> dict[str, Any]:
    metric = {"container_name": container, "hostname": "infra", "exported_hostname": host, **labels}
    return {"metric": metric, "value": [0, value]}


OUTDATED = [_series("dozzle", "infra vm"), _series("sonarr", "media vm"), _series("fresh", "media vm", "0")]
INFO = [
    _series("dozzle", "infra vm", current_version="v11.5.0", available_version="v11.6.1"),
    _series("sonarr", "media vm", current_version="4.0.1", available_version="4.0.2"),
]


def _vector(outdated: list[dict[str, Any]], info: list[dict[str, Any]]) -> AsyncMock:
    return AsyncMock(side_effect=lambda query: outdated if query.startswith("container_image_outdated") else info)


class TestCollectImageUpdates:
    async def test_outdated_containers_with_the_advisor_verdict(self, mock_settings: Any) -> None:
        verdicts = {"dozzle": ("hold", "too new")}
        mock_settings.report_upgrade_commands = "make media-stack-upgrade=sonarr radarr;make other=x"
        with (
            patch.object(updates_mod, "_vector", _vector(OUTDATED, INFO)),
            patch.object(updates_mod, "_advisor_verdicts", return_value=verdicts),
        ):
            data = await collect_image_updates()
        assert data == ImageUpdatesData(
            updates=[
                _update("dozzle", "infra vm", "v11.5.0", "v11.6.1", advisor="hold", reason="too new"),
                _update("sonarr", "media vm", "4.0.1", "4.0.2", command="make media-stack-upgrade"),
            ],
            advisor_ok=True,
        )

    async def test_the_exporter_failing_gives_none(self, mock_settings: Any) -> None:
        with patch.object(updates_mod, "_vector", AsyncMock(side_effect=httpx.ReadTimeout("slow"))):
            assert await collect_image_updates() is None

    async def test_the_advisor_failing_lists_everything_by_hand(self, mock_settings: Any) -> None:
        with (
            patch.object(updates_mod, "_vector", _vector(OUTDATED, INFO)),
            patch.object(updates_mod, "_advisor_verdicts", side_effect=sqlite3.OperationalError("locked")),
        ):
            data = await collect_image_updates()
        assert data is not None
        assert data["advisor_ok"] is False
        assert all(u["advisor"] is None for u in data["updates"])

    def test_verdicts_from_the_store(self, mock_settings: Any, tmp_path: Any) -> None:
        path = tmp_path / "advisor.db"
        path.touch()
        mock_settings.upgrade_advisor_db_path = str(path)
        verdict = MagicMock(container="dozzle", verdict="hold", summary="too new: first seen 2026-12-06")
        upgrade = MagicMock(container="loki", verdict="upgrade", summary="Apply this patch: it fixes a CVE")
        # More than the tool's 50: every container is read (the security review, 2026-12-08).
        many = [MagicMock(container=f"c{n}", verdict="hold", summary="too new: x") for n in range(60)]
        conn = MagicMock()
        with (
            patch.object(updates_mod.store, "connect_readonly", return_value=conn) as connect,
            patch.object(updates_mod.store, "latest_verdicts", return_value=[verdict, upgrade, *many]),
        ):
            verdicts = updates_mod._advisor_verdicts()
        assert (verdicts["dozzle"], verdicts["loki"], len(verdicts)) == (("hold", "too new"), ("upgrade", ""), 62)
        connect.assert_called_once_with(str(path))
        conn.close.assert_called_once()

    def test_a_missing_store_file_raises(self, mock_settings: Any, tmp_path: Any) -> None:
        mock_settings.upgrade_advisor_db_path = str(tmp_path / "gone.db")
        with pytest.raises(FileNotFoundError):
            updates_mod._advisor_verdicts()

    def test_no_store_configured(self, mock_settings: Any) -> None:
        mock_settings.upgrade_advisor_db_path = ""
        assert updates_mod._advisor_verdicts() == {}

    def test_a_long_hold_reason_is_cut(self) -> None:
        reason = updates_mod._reason("hold", "x" * 80 + ": rest")
        assert len(reason) == updates_mod.HOLD_REASON_CHARS
        assert reason.endswith("…")


# ---------------------------------------------------------------------------
# The view and its renderings
# ---------------------------------------------------------------------------


class TestImageUpdatesSection:
    def test_board_row_is_grey_and_counts_the_ones_by_hand(self) -> None:
        assert board(view_of(empty_data(image_updates=UPDATES)))["Image updates"] == (
            "none",
            "6 newer images · 5 to upgrade by hand",
        )

    def test_board_row_red_when_one_waits_for_john(self) -> None:
        waiting = ImageUpdatesData(updates=[_update("navidrome", "music lxc", advisor="needs_you")], advisor_ok=True)
        view = view_of(empty_data(image_updates=waiting))
        assert board(view)["Image updates"] == ("act", "1 newer image · 1 waiting for your approval")
        assert view.board[-1].label == "Image updates"  # red goes last

    def test_board_row_green_when_every_image_is_up_to_date(self) -> None:
        view = view_of(empty_data(image_updates=ImageUpdatesData(updates=[], advisor_ok=True)))
        assert board(view)["Image updates"] == ("ok", "every image up to date")
        assert "Every image is up to date." in render_text(view)
        assert "Every image is up to date." in render_html(view)

    def test_text(self) -> None:
        text = render_text(view_of(empty_data(image_updates=UPDATES)))
        part = section(text, "## Image updates", "## Log errors")
        assert part.startswith("## Image updates\n\n**6 containers have a newer image.**\n")
        assert "To upgrade by hand (5):\n" in part
        # One line per host and command (John, 2026-12-08), the groups without a command last.
        assert "- agent lxc · no make target: onecli-postgres-1\n" in part
        assert "- infra vm · no make target: portainer\n" in part
        assert (
            "- media vm · make media-stack-upgrade: prowlarr (2.6 → 3.1, major), sonarr\n"
            "- media vm · no make target: <x>\n"
        ) in part
        assert "The Upgrade Advisor deploys these itself: dozzle (held: too new)." in part

    def test_html_sits_after_needs_you_and_escapes(self) -> None:
        page = render_html(view_of(empty_data(image_updates=UPDATES)))
        assert page.index("Needs you</div>") < page.index("Image updates</div>") < page.index("Log errors</div>")
        part = section(page, "Image updates</div>", "Log errors</div>")
        assert "6 containers have a newer image</p>" in part
        # The host is the subheading, dark, with its command on the same line.
        assert re.search(r'color:#101828;[^"]*">media vm &nbsp;<code[^>]*>make media-stack-upgrade</code></div>', part)
        assert re.search(r'">agent lxc &nbsp;<span[^>]*>no make target</span></div>', part)
        # Every container a pill coloured by its update: green minor, orange major, white unknown; escaped.
        assert re.search(r"background:#fef6ee;[^>]*>prowlarr · 2\.6 → 3\.1</span>", part)
        assert re.search(r"background:#ecfdf3;[^>]*>sonarr</span>", part)
        assert re.search(r"background:#ffffff;[^>]*>onecli-postgres-1</span>", part)
        assert ">&lt;x&gt;</span>" in part and "<x>" not in part
        assert re.search(r"background:#ecfdf3;[^>]*>dozzle · held: too new</span>", part)
        # One pill per container and no colour key (John, 2026-12-09).
        assert part.count("border-radius:10px;") == 6
        assert ">major version</span>" not in part and ">version unknown</span>" not in part
        # The headline is the size of "To upgrade by hand": no font-size of its own.
        assert '<p style="font-weight:600;margin:0 0 10px;">6 containers have a newer image</p>' in part
        assert "#f9fafb" not in part  # no grey pill left

    def test_a_waiting_one_is_red(self) -> None:
        data = ImageUpdatesData(
            updates=[
                _update("navidrome", "music lxc", advisor="needs_you"),
                _update("loki", "infra", advisor="upgrade"),
            ],
            advisor_ok=True,
        )
        page = render_html(view_of(empty_data(image_updates=data)))
        assert re.search(r"background:#fef3f2;color:#b42318;\">navidrome · waiting for you</span>", page)
        assert re.search(r"background:#ecfdf3;[^>]*>loki · upgrade approved</span>", page)
        assert "To upgrade by hand" not in page

    @pytest.mark.parametrize(
        ("current", "available", "kind"),
        [
            ("6.4.4.10685-ls323", "7.0.3.10918-ls330", "major"),
            ("v11.5.0", "v11.6.1", "minor"),
            ("4.0.20.3014-ls1", "4.0.20.3014-ls8", "minor"),
            ("latest", "latest", "minor"),  # the same tag rebuilt
            ("24.04", "24.04", "minor"),
            ("", "3.22.1", "unknown"),
            ("", "", "unknown"),
            ("?", "?", "unknown"),
            ("main", "dev", "unknown"),
        ],
    )
    def test_update_kind(self, current: str, available: str, kind: str) -> None:
        assert update_kind(current, available) == kind

    def test_advisor_unread_note(self) -> None:
        data = ImageUpdatesData(updates=UPDATES["updates"], advisor_ok=False)
        text = render_text(view_of(empty_data(image_updates=data)))
        assert "The Upgrade Advisor's store could not be read, so every image is listed under by hand." in text

    def test_no_data(self) -> None:
        view = view_of(empty_data())
        assert board(view)["Image updates"] == ("none", "no data")
        assert "## Image updates\n\nNo data: Prometheus did not answer." in render_text(view)


class TestDataStorageSection:
    def _data(self) -> Any:
        tank = _disk("tank", "NAS", 9_200 * GB, 16_100 * GB)
        return {**fixture_20261201(), "storage": _storage(tank, _disk("local-zfs", "Proxmox", 345 * GB, 467 * GB))}

    def test_board_names_the_fullest_disk(self) -> None:
        assert board(view_of(self._data()))["Data storage"] == (
            "ok",
            "18 of 18 backups fresh · fullest: local-zfs (Proxmox) 74%",
        )

    def test_board_red_when_a_disk_is_over_85_percent(self) -> None:
        data = empty_data(storage=_storage(_disk("tank", "NAS", 90, 100)))
        assert board(view_of(data))["Data storage"] == ("act", "fullest: tank (NAS) 90%")

    def test_text_and_html(self) -> None:
        view = view_of(self._data())
        text = render_text(view)
        assert "- tank (NAS): 57% full, 9.2 of 16.1 TB\n" in text
        assert "- local-zfs (Proxmox): 74% full, 345 of 467 GB\n" in text
        assert "- backups (PBS): 50% full, 489 of 983 GB\n" in text
        # Fullest first (John, 2026-12-08), whatever the source.
        order = [text.index(f"- {name}") for name in ("All 18", "local-zfs", "tank", "backups (PBS)")]
        assert order == sorted(order)
        page = render_html(view)
        part = section(page, "Data storage</div>", "Claude cost")
        assert re.search(r'tank <span style="font-size:11px;color:#475467;">NAS</span>', part)
        assert "width:57%" in part
        assert "#d92d20" not in part

    def test_a_full_disk_is_red_in_the_table(self) -> None:
        page = render_html(view_of(empty_data(storage=_storage(_disk("tank", "NAS", 90, 100)))))
        part = section(page, "Data storage</div>", "Claude cost")
        assert "background:#d92d20" in part
        assert 'font-weight:600;">90%</td>' in part

    def test_a_missing_source_is_named(self) -> None:
        data = empty_data(storage=_storage(_disk("local-zfs", "Proxmox", 1, 2), missing=["NAS"]))
        text = render_text(view_of(data))
        assert "No data from NAS or PBS." in text
        assert html.escape("No data from NAS or PBS.") in render_html(view_of(data))

    def test_no_data_at_all(self) -> None:
        text = render_text(view_of(empty_data()))
        assert "## Data storage\n\nNo data: PBS, TrueNAS and Proxmox did not answer or are not configured." in text


class TestNeedsYouRules:
    def test_a_full_disk_and_a_waiting_update(self) -> None:
        waiting = ImageUpdatesData(updates=[_update("navidrome", "music lxc", advisor="needs_you")], advisor_ok=True)
        data = empty_data(storage=_storage(_disk("tank", "NAS", 90, 100)), image_updates=waiting)
        assert [(i.title, i.action) for i in rule_based_needs_you(data)] == [
            ("NAS disk tank is 90% full.", "Find what grew and delete or move it, or add space."),
            (
                "The Upgrade Advisor waits for your approval: navidrome.",
                "Read its verdict in the advisor email and approve or skip it.",
            ),
        ]

    def test_the_llm_sees_both(self) -> None:
        data = empty_data(storage=_storage(_disk("tank", "NAS", 57, 100)), image_updates=UPDATES)
        payload = _needs_you_input(data)
        assert payload["disks_percent_used"] == {"NAS tank": 57.0}
        assert payload["image_updates_waiting_for_john"] == []
        empty = _needs_you_input(empty_data())
        assert (empty["disks_percent_used"], empty["image_updates_waiting_for_john"]) == (None, None)


class TestUpgradeCommands:
    def test_parse(self) -> None:
        raw = " make media-stack-upgrade = gluetun sonarr ;;make nanoclaw-broker-upgrade V=sha-1=broker;make x=sonarr"
        assert parse_upgrade_commands(raw) == {
            "gluetun": "make media-stack-upgrade",
            "sonarr": "make x",  # named twice: the last command wins
            "broker": "make nanoclaw-broker-upgrade V=sha-1",  # the command keeps its own "="
        }
        assert parse_upgrade_commands("") == {}

    @pytest.mark.parametrize("raw", ["make a", "=sonarr", "make a=", "make a=b;oops"])
    def test_malformed_is_refused(self, raw: str) -> None:
        with pytest.raises(ValueError, match="REPORT_UPGRADE_COMMANDS item"):
            parse_upgrade_commands(raw)

    def test_the_setting_is_checked_at_startup(self) -> None:
        from pydantic import ValidationError

        from src.config import Settings

        with pytest.raises(ValidationError, match="REPORT_UPGRADE_COMMANDS"):
            Settings(report_upgrade_commands="make a")  # pyright: ignore[reportCallIssue]
