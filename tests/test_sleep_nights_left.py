"""Sleep goals count the nights left in the period (goal reminder banner)."""
from datetime import date, timedelta

import pandas as pd
import pytest

from utils import goal_estimate, nights_left_text

TZ = "Europe/Zurich"
GOAL = {"type": "calendar", "name": "Sleep", "period": "week", "min": 50.0, "max": None}
SETTINGS = {"goals_sleep_estimate": "usual"}


def nights(last_wake_day):
    """Recorded nights 23:00–07:00 for 4 weeks, the last one waking up on `last_wake_day`."""
    rows = []
    for i in range(28):
        wake = pd.Timestamp(last_wake_day - timedelta(days=i), tz=TZ) + pd.Timedelta(hours=7)
        rows.append({"calendar": "Sleep", "event_name": "Sleep", "start": wake - pd.Timedelta(hours=8),
                     "end": wake})
    df = pd.DataFrame(rows)
    df["duration_hours"] = 8.0
    return df


@pytest.mark.parametrize("now, last_wake_day, left", [
    ("2026-12-10 15:00", date(2026, 12, 10), 3),  # Thursday afternoon: Thu→Fri, Fri→Sat, Sat→Sun
    ("2026-12-10 03:00", date(2026, 12, 9), 4),   # Thursday 03:00, still in bed: this night counts too
    ("2026-12-10 15:00", date(2026, 12, 9), 3),   # last night not synced yet: it's over all the same
    ("2026-12-13 12:00", date(2026, 12, 13), 0),  # Sunday: tonight belongs to next week
])
def test_sleep_goal_counts_nights_left(now, last_wake_day, left):
    now = pd.Timestamp(now, tz=TZ)
    est = goal_estimate(nights(last_wake_day), GOAL, "sleep", date(2026, 12, 7), date(2026, 12, 14), now, SETTINGS)
    assert est["nights_left"] == left


def test_nights_left_text():
    assert nights_left_text(1) == "1 night left"
    assert nights_left_text(3) == "3 nights left"
