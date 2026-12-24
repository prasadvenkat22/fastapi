"""The force close moves ahead of a 13:00 close."""
from datetime import datetime

import pytest

from trading_engine import nodes


@pytest.mark.parametrize("day,hhmm,past", [
    (24, "12:44", False), (24, "12:45", True), (24, "13:00", True),     # 2026-12-24 closes at 13:00
    (23, "12:45", False), (23, "15:34", False), (23, "15:35", True),
])
def test_cutoff_follows_the_session_close(day, hhmm, past):
    now = datetime(2026, 12, day, *map(int, hhmm.split(":")))
    assert nodes.is_past_force_close(15, 35, now=now) is past


def test_an_earlier_setting_still_wins_on_a_half_day():
    assert nodes.is_past_force_close(12, 0, now=datetime(2026, 12, 24, 12, 0))
