"""The weekly report's Disk spindowns and Power sections (John, 2026-12-08).

The collectors (``src/report/hardware.py``) with Prometheus and TrueNAS faked, the Grafana colours, then the view and
both renderings.
"""

from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from src.agent.tools.truenas_rpc import TruenasError
from src.report import hardware as hardware_mod
from src.report.hardware import PowerData, SpindownData, collect_power, collect_spindowns
from src.report.render import POWER_STEPS, power_colours, render_html, render_text, spindown_colour
from tests.test_report import fixture_20261201, section, view_of
from tests.test_report_storage_updates import _truenas

WWN = "/dev/disk/by-id/wwn-0x"
SERIES = [
    {"metric": {"device_id": f"{WWN}5000c500eb19921b", "hostname": "truenas"}, "value": [0, "30"]},
    {"metric": {"device_id": f"{WWN}5000c500f7425581", "hostname": "truenas"}, "value": [0, "17"]},
]
DISKS = [
    {"name": "sdg", "serial": "K3S04BKQ", "lunid": "5000c500eb19921b", "pool": "tank"},
    {"name": "sdf", "serial": "WWZ5TZSF", "lunid": "5000C500F7425581", "pool": "backup"},
    {"name": "sdd", "serial": "drive-scsi0", "lunid": None, "pool": "boot-pool"},
]


class TestCollectSpindowns:
    async def test_named_by_pool_and_serial(self, mock_settings: Any) -> None:
        with (
            patch.object(hardware_mod, "_vector", AsyncMock(return_value=SERIES)) as vector,
            patch.object(hardware_mod, "truenas_session", _truenas(DISKS)),
        ):
            data = await collect_spindowns(7)
        assert data == SpindownData(
            disks=[
                {"name": "backup · WWZ5TZSF", "spindowns": 17, "per_day": 2.4},
                {"name": "tank · K3S04BKQ", "spindowns": 30, "per_day": 4.3},
            ],
            days=7,
        )
        query = vector.await_args.args[0]
        assert "[7d:1m]" in query and 'disk_power_state{type="hdd"}' in query

    @pytest.mark.parametrize("error", [TruenasError("login failed"), OSError("refused")])
    async def test_wwn_names_without_truenas(self, mock_settings: Any, error: BaseException) -> None:
        with (
            patch.object(hardware_mod, "_vector", AsyncMock(return_value=SERIES)),
            patch.object(hardware_mod, "truenas_session", _truenas(error)),
        ):
            data = await collect_spindowns(7)
        assert data is not None
        assert [d["name"] for d in data["disks"]] == ["5000c500eb19921b", "5000c500f7425581"]

    async def test_truenas_not_configured(self, mock_settings: Any) -> None:
        mock_settings.truenas_url = ""
        with patch.object(hardware_mod, "_vector", AsyncMock(return_value=SERIES[:1])):
            data = await collect_spindowns(7)
        assert data is not None and data["disks"][0]["name"] == "5000c500eb19921b"

    async def test_odd_series_are_skipped(self, mock_settings: Any) -> None:
        odd = [
            {"metric": {"device_id": "/dev/sdx"}, "value": [0, "NaN"]},
            {"metric": {"device_id": "/dev/sdy"}, "value": [0]},
            {"metric": "nonsense", "value": [0, "3"]},
            {"metric": {"device_id": "/dev/sdz"}, "value": [0, "lots"]},
        ]
        mock_settings.truenas_url = ""
        with patch.object(hardware_mod, "_vector", AsyncMock(return_value=odd)):
            data = await collect_spindowns(7)
        assert data == SpindownData(disks=[{"name": "?", "spindowns": 3, "per_day": 0.4}], days=7)

    @pytest.mark.parametrize("error", [httpx.ConnectError("down"), ValueError("Prometheus error")])
    async def test_none_when_prometheus_fails(self, mock_settings: Any, error: Exception) -> None:
        with patch.object(hardware_mod, "_vector", AsyncMock(side_effect=error)):
            assert await collect_spindowns(7) is None


class TestCollectPower:
    async def test_average_and_energy(self, mock_settings: Any) -> None:
        series = [{"metric": {}, "value": [0, "77.39548"]}]
        with patch.object(hardware_mod, "_vector", AsyncMock(return_value=series)) as vector:
            data = await collect_power(7)
        assert data == PowerData(entity="sensor.tech_shelf_power", average_w=77.4, kwh=13.0, days=7)
        assert vector.await_args.args[0] == (
            'avg_over_time(homeassistant_sensor_power_w{entity="sensor.tech_shelf_power"}[7d])'
        )

    async def test_none_when_not_configured(self, mock_settings: Any) -> None:
        mock_settings.report_power_entity = ""
        assert await collect_power(7) is None

    @pytest.mark.parametrize("answer", [[], [{"value": [0, "NaN"]}]])
    async def test_none_without_a_reading(self, mock_settings: Any, answer: list[Any]) -> None:
        with patch.object(hardware_mod, "_vector", AsyncMock(return_value=answer)):
            assert await collect_power(7) is None

    async def test_none_when_prometheus_fails(self, mock_settings: Any) -> None:
        with patch.object(hardware_mod, "_vector", AsyncMock(side_effect=httpx.ConnectError("down"))):
            assert await collect_power(7) is None


class TestGrafanaColours:
    @pytest.mark.parametrize(
        ("per_day", "colour"),
        [(0, "#73bf69"), (-1, "#73bf69"), (10, "#fade2a"), (20, "#f2495c"), (99, "#f2495c"), (5, "#b6ce4a")],
    )
    def test_spindowns_green_yellow_red(self, per_day: float, colour: str) -> None:
        assert spindown_colour(per_day) == colour

    @pytest.mark.parametrize(
        ("watts", "background"),
        [(60, "#37872d"), (72.9, "#37872d"), (73, "#96d98d"), (77.4, "#fade2a"), (80, ""), (120, "")],
    )
    def test_power_thresholds(self, watts: float, background: str) -> None:
        assert power_colours(watts)[0] == background
        assert POWER_STEPS[-1][0] == 80.0


def _data() -> Any:
    data = fixture_20261201()
    data["spindowns"] = SpindownData(
        disks=[
            {"name": "backup · WWZ5TZSF", "spindowns": 17, "per_day": 2.4},
            {"name": "tank · K3S04BKQ", "spindowns": 150, "per_day": 21.4},
        ],
        days=7,
    )
    data["power"] = PowerData(entity="sensor.tech_shelf_power", average_w=77.4, kwh=13.0, days=7)
    return data


class TestSections:
    def test_text(self) -> None:
        text = render_text(view_of(_data()))
        spindowns = section(text, "## Disk spindowns", "## Power")
        assert "- backup · WWZ5TZSF: 2.4 a day (17 in 7 days)" in spindowns
        assert "- tank · K3S04BKQ: 21.4 a day (150 in 7 days)" in spindowns
        assert "tech shelf: 77.4 W on average, 13.0 kWh over 7 days." in section(text, "## Power", "## Claude cost")

    def test_html_colours(self) -> None:
        page = render_html(view_of(_data()))
        spindowns = section(page, "Disk spindowns", "Power")
        assert "background:#f2495c;" in spindowns  # 21.4 a day: past the top of the scale, red
        assert "a day, on average" in spindowns
        power = section(page, "Power", "Claude cost")
        assert "background:#fade2a;" in power and "77.4 W" in power and "tech shelf" in power

    def test_power_above_the_top_step_has_no_colour(self) -> None:
        data = _data()
        data["power"] = PowerData(entity="sensor.tech_shelf_power", average_w=85.0, kwh=14.3, days=7)
        power = section(render_html(view_of(data)), "Power", "Claude cost")
        assert "background:" not in power and "85.0 W" in power

    def test_no_data(self) -> None:
        data = fixture_20261201()
        text = render_text(view_of(data))
        assert "## Disk spindowns\n\nNo data: Prometheus did not answer." in text
        assert "## Power\n\nNo data: Prometheus has no reading for the power sensor." in text
        data["spindowns"] = SpindownData(disks=[], days=7)
        assert "No spinning disks reported." in render_text(view_of(data))
        assert "No spinning disks reported." in render_html(view_of(data))

    def test_one_day_period(self) -> None:
        data = _data()
        data["spindowns"] = SpindownData(disks=[{"name": "tank", "spindowns": 4, "per_day": 4.0}], days=1)
        data["power"] = PowerData(entity="sensor.rack_power", average_w=50.0, kwh=1.2, days=1)
        text = render_text(view_of(data))
        assert "- tank: 4.0 a day (4 in 1 day)" in text
        assert "rack: 50.0 W on average, 1.2 kWh over 1 day." in text
