from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from tools.backtest import known_until

AMS, UTC = ZoneInfo("Europe/Amsterdam"), ZoneInfo("UTC")


def at(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=AMS).astimezone(UTC)


def test_before_15_only_today_is_known():
    assert known_until(at(2026, 11, 18, 14, 45), 15) == at(2026, 11, 19, 0)


def test_from_15_tomorrow_until_midnight_is_known():
    assert known_until(at(2026, 11, 18, 15, 0), 15) == at(2026, 11, 20, 0)


def test_dst_day_boundary_is_local_midnight():
    # 25 Oct 2026 has 25 local hours; tomorrow's end is still local midnight.
    end = known_until(at(2026, 10, 24, 16), 15)
    assert end == at(2026, 10, 26, 0) and end.astimezone(AMS).hour == 0
