"""Crontab weekday numbers mean what crontab(5) says: 0 and 7 are Sunday, 1 is Monday.

APScheduler's ``CronTrigger.from_crontab`` counts weekdays from Monday = 0, so ``1,4`` fired on Tuesday and Friday:
the image digest meant for Monday and Thursday went out on Tue 1, Fri 4 and Tue 8 Dec 2026 (Loki, sre-agent).
"""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from src.config import Settings
from src.report.scheduler import cron_trigger, crontab_weekdays

TZ = "Europe/Amsterdam"
# Tuesday 8 December 2026, 12:00 in Amsterdam.
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=ZoneInfo(TZ))


def _next_days(expr: str, count: int = 4) -> list[str]:
    trigger = cron_trigger(expr, TZ)
    out: list[str] = []
    moment = NOW
    previous = None
    for _ in range(count):
        fire = trigger.get_next_fire_time(previous, moment)
        out.append(fire.strftime("%a %d"))
        previous, moment = fire, fire
    return out


class TestWeekdayNumbers:
    def test_one_and_four_are_monday_and_thursday(self) -> None:
        assert _next_days("0 10 * * 1,4") == ["Thu 10", "Mon 14", "Thu 17", "Mon 21"]

    def test_zero_and_seven_are_sunday(self) -> None:
        assert _next_days("0 10 * * 0", 2) == ["Sun 13", "Sun 20"]
        assert _next_days("0 10 * * 7", 2) == ["Sun 13", "Sun 20"]

    def test_a_range_across_sunday(self) -> None:
        assert crontab_weekdays("0-2") == "sun,mon,tue"
        assert crontab_weekdays("5-7") == "fri,sat,sun"

    def test_a_step(self) -> None:
        assert crontab_weekdays("*/2") == "sun,tue,thu,sat"
        assert crontab_weekdays("1-5/2") == "mon,wed,fri"

    def test_names_and_star_pass_through(self) -> None:
        assert crontab_weekdays("*") == "*"
        assert crontab_weekdays("tue") == "tue"
        assert crontab_weekdays("mon-fri") == "mon-fri"
        # 12:00 on a Tuesday: tonight is the next one.
        assert _next_days("0 20 * * tue", 2) == ["Tue 08", "Tue 15"]

    def test_mixed_names_and_numbers(self) -> None:
        assert crontab_weekdays("mon,4") == "mon,thu"

    @pytest.mark.parametrize("bad", ["8", "1-9", "x"])
    def test_out_of_range_is_refused(self, bad: str) -> None:
        with pytest.raises(ValueError):
            cron_trigger(f"0 10 * * {bad}", TZ)

    @pytest.mark.parametrize("bad", ["mon/2", "1-5/0", "5-1"])
    def test_steps_on_names_zero_steps_and_backward_ranges_are_refused(self, bad: str) -> None:
        with pytest.raises(ValueError):
            crontab_weekdays(bad)

    def test_a_daily_cron_is_unchanged(self) -> None:
        assert _next_days("0 7 * * *", 3) == ["Wed 09", "Thu 10", "Fri 11"]


def test_the_image_digest_default_names_its_days() -> None:
    """The default reads the same in any cron dialect."""
    assert Settings.model_fields["image_digest_cron"].default == "0 10 * * mon,thu"
