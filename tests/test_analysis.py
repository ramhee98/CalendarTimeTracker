"""Tests for the pure pandas helpers in analysis.py (no Streamlit, no files)."""
from datetime import date

import pandas as pd
import pytest

from analysis import (
    all_day_mask, awake_factors, clip_to_range, counts_times, drop_duplicate_events, evaluate_goal, format_goal_amount, goal_amount, find_overlaps, goal_events, goal_met, goal_periods_between,
    goal_status, goal_target_text, hours_by_period, split_by_period, is_all_day, keep_in_touch_status, long_event_mask,
    longest_run, name_matches, next_goal_status, next_period_start, occurrence_summary, occurrences_by_period,
    on_time_counts, on_wake_day, period_label, period_start, restore_bed_times, seen_gaps, shift_periods,
    union_hours, usual_gap_days,
)

TZ = "Europe/Zurich"


def ts(text):
    return pd.Timestamp(text, tz=TZ)


def events(*rows, **extra):
    """Events DataFrame from (name, start, end[, calendar]) tuples, as the pages build it."""
    records = []
    for row in rows:
        name, start, end = row[:3]
        calendar = row[3] if len(row) > 3 else "Work"
        records.append({"event_name": name, "start": ts(start), "end": ts(end), "calendar": calendar,
                        "category": extra.get("category", "Main")})
    df = pd.DataFrame(records, columns=["event_name", "start", "end", "calendar", "category"])
    if not df.empty:
        df["start"] = pd.to_datetime(df["start"]).dt.tz_convert(TZ)
        df["end"] = pd.to_datetime(df["end"]).dt.tz_convert(TZ)
    df["duration_hours"] = (df["end"] - df["start"]).dt.total_seconds() / 3600
    return df


def all_day(name, first, days, calendar="Travel"):
    """An all-day event as calendar_store stores it: whole days from noon UTC."""
    start = pd.Timestamp(f"{first} 12:00", tz="UTC")
    end = start + pd.Timedelta(days=days)
    return pd.DataFrame([{"event_name": name, "start": start.tz_convert(TZ), "end": end.tz_convert(TZ),
                          "calendar": calendar, "category": "Main", "duration_hours": days * 24.0}])


# --- Periods ---

@pytest.mark.parametrize("period, day, expected", [
    ("day", date(2026, 3, 18), date(2026, 3, 18)),
    ("week", date(2026, 3, 18), date(2026, 3, 16)),   # Wednesday -> Monday
    ("week", date(2026, 3, 16), date(2026, 3, 16)),
    ("month", date(2026, 3, 18), date(2026, 3, 1)),
])
def test_period_start(period, day, expected):
    assert period_start(period, day) == expected


def test_next_period_start_and_shift():
    assert next_period_start("month", date(2026, 1, 1)) == date(2026, 2, 1)
    assert next_period_start("month", date(2026, 12, 1)) == date(2027, 1, 1)
    assert next_period_start("week", date(2026, 3, 16)) == date(2026, 3, 23)
    assert shift_periods("month", date(2026, 3, 1), -3) == date(2025, 12, 1)
    assert shift_periods("week", date(2026, 3, 16), 2) == date(2026, 3, 30)


def test_period_label_uses_iso_weeks():
    assert period_label("week", date(2026, 12, 28)) == "2026-W53"
    assert period_label("week", date(2024, 12, 30)) == "2025-W01"
    assert period_label("month", date(2026, 3, 1)) == "2026-03"


# --- Clipping and hours per period ---

def test_hours_by_period_splits_events_at_midnight_and_fills_empty_days():
    df = events(("Late", "2026-03-16 22:00", "2026-03-17 02:00"))
    out = hours_by_period(df, "day", date(2026, 3, 16), date(2026, 3, 18))
    assert out["hours"].tolist() == [2.0, 2.0, 0.0]


def test_hours_by_period_by_group():
    df = events(("A", "2026-03-16 09:00", "2026-03-16 10:00", "Work"),
                ("B", "2026-03-24 09:00", "2026-03-24 11:00", "Sport"))
    out = hours_by_period(df, "week", date(2026, 3, 16), date(2026, 3, 29), "calendar")
    assert out.loc[date(2026, 3, 16), "Work"] == 1.0
    assert out.loc[date(2026, 3, 23), "Sport"] == 2.0
    assert out.loc[date(2026, 3, 23), "Work"] == 0.0


def test_clip_to_range_counts_only_the_part_inside_across_dst():
    # DST starts on 29 March 2026: that day has 23 hours in Zurich.
    df = events(("Trip", "2026-03-28 00:00", "2026-03-31 00:00"))
    out = clip_to_range(df, date(2026, 3, 29), date(2026, 3, 29))
    assert out["duration_hours"].iloc[0] == pytest.approx(23.0)


# --- Long events, overlaps ---

def test_is_all_day_and_long_event_mask():
    df = pd.concat([all_day("Trip", "2026-03-10", 3),
                    events(("Meeting", "2026-03-10 09:00", "2026-03-10 10:00")),
                    events(("Hike", "2026-03-11 06:00", "2026-03-12 00:00"))], ignore_index=True)
    assert is_all_day(df["start"], df["end"]).tolist() == [True, False, False]
    assert long_event_mask(df, max_hours=16).tolist() == [True, False, True]


def test_find_overlaps_and_union_hours():
    df = events(("A", "2026-03-16 09:00", "2026-03-16 11:00", "Work"),
                ("B", "2026-03-16 10:00", "2026-03-16 12:00", "Private"),
                ("C", "2026-03-16 13:00", "2026-03-16 14:00", "Work"))
    pairs = find_overlaps(df)
    assert len(pairs) == 1
    assert pairs.iloc[0]["overlap_hours"] == 1.0
    assert {pairs.iloc[0]["event_a"], pairs.iloc[0]["event_b"]} == {"A", "B"}
    assert union_hours(df) == 4.0


def test_awake_factors_takes_out_the_nights_of_a_trip():
    # A 3-day all-day trip spans 2 nights of 8h: 56 of 72 hours count.
    trip = all_day("Trip", "2026-06-10", 3)
    assert awake_factors(trip, night_hours=8.0).iloc[0] == pytest.approx(56 / 72)
    # A daytime event overlaps no night.
    day = events(("Day out", "2026-06-10 07:00", "2026-06-10 23:00"))
    assert awake_factors(day, night_hours=8.0).iloc[0] == pytest.approx(1.0)


# --- Sleep on the wake-up day ---

def test_on_wake_day_moves_a_night_to_its_wake_up_day_and_back():
    df = events(("Sleep", "2026-03-15 23:00", "2026-03-16 07:00", "Sleep"))
    moved = on_wake_day(df)
    assert moved["start"].iloc[0] == ts("2026-03-16 00:00")
    # Sunday night counts fully on Monday, in Monday's week.
    week = hours_by_period(moved, "week", date(2026, 3, 9), date(2026, 3, 22))
    assert week["hours"].tolist() == [0.0, pytest.approx(8.0)]
    back = restore_bed_times(moved)
    assert back["start"].iloc[0] == ts("2026-03-15 23:00")
    assert back["hours_factor"].iloc[0] == pytest.approx(1.0)


# --- Goals ---

def goal(**kw):
    return {"type": "calendar", "name": "Sport", "period": "week", "min": None, "max": None, **kw}


def test_goal_met_and_target_text():
    assert goal_met(goal(min=4.0), 4.0)
    assert not goal_met(goal(min=4.0), 3.9)
    assert not goal_met(goal(max=2.0), 2.5)
    assert goal_target_text(goal(min=1.0, max=8.0)) == "1–8h"
    assert goal_target_text(goal(type="tag", name="☕ Coffee", max=2.0)) == "≤ 2×"


@pytest.mark.parametrize("g, done, booked, key", [
    (goal(min=4.0), 4.0, 4.0, "met"),
    (goal(min=4.0), 2.0, 4.5, "on_track"),
    (goal(min=4.0), 1.0, 2.0, "behind"),
    (goal(max=2.0), 2.5, 2.5, "over"),
    (goal(max=2.0), 1.0, 3.0, "at_risk"),
    (goal(max=2.0), 1.0, 1.5, "met"),
])
def test_goal_status(g, done, booked, key):
    assert goal_status(g, done, booked)[0] == key


def test_next_goal_status():
    assert next_goal_status(goal(min=4.0), 1.5) == ("behind", "⚠️ 2.5h still to plan")
    assert next_goal_status(goal(min=4.0), 4.0)[0] == "on_track"
    assert next_goal_status(goal(min=4.0), 1.0, expected=4.5)[1] == "📈 On track (estimated)"


def test_event_goals_match_names_like_search():
    df = events(("PureGym", "2026-03-16 07:00", "2026-03-16 08:00", "Private"),
                ("Gym class", "2026-03-17 07:00", "2026-03-17 08:30", "Sport"),
                ("Lunch", "2026-03-17 12:00", "2026-03-17 13:00", "Private"))
    assert goal_events(df, goal(type="event", name="gym"))["event_name"].tolist() == ["PureGym", "Gym class"]
    assert goal_events(df, goal(type="event", name="Pure*Gym")).shape[0] == 1


def test_event_goals_counting_times():
    g = goal(type="event", name="gym", unit="times", min=3.0)
    df = events(("Gym", "2026-03-16 07:00", "2026-03-16 08:00", "Private"),
                ("Gym", "2026-03-16 07:00", "2026-03-16 08:00", "Sport"),     # same event, other calendar
                ("Gym", "2026-03-18 18:00", "2026-03-18 19:30", "Private"),
                ("Gym", "2026-03-20 18:00", "2026-03-20 19:00", "Private"),
                ("Gym", "2026-03-23 07:00", "2026-03-23 08:00", "Private"))
    sub = goal_events(df, g)
    assert counts_times(g) and not counts_times(goal(type="event", name="gym"))
    assert not counts_times(goal(unit="times"))   # only event goals can count times
    assert counts_times(goal(type="tag", name="☕ Coffee"))
    assert goal_amount(g, sub, date(2026, 3, 16), date(2026, 3, 23)) == 3.0
    # Done counts events that started before now.
    assert goal_amount(g, sub, date(2026, 3, 16), date(2026, 3, 23), now=ts("2026-03-18 18:30")) == 2.0
    assert goal_target_text(g) == "≥ 3×"
    assert format_goal_amount(g, 2.0) == "2×"
    assert goal_status(g, 1.0, 2.0) == ("behind", "⚠️ 1× short even with booked events")
    assert next_goal_status(g, 1.0) == ("behind", "⚠️ 2× still to plan")
    r = evaluate_goal(df, g, ts("2026-03-24 12:00"), history=4)
    assert r["history"]["value"].tolist() == [3.0]
    assert r["streak"] == 1
    assert r["done"] == 1.0


def test_tag_goals_counting_days():
    tags = pd.DataFrame([("🍷 Wine", date(2026, 3, 10)), ("🍷 Wine", date(2026, 3, 17)), ("🍷 Wine", date(2026, 3, 17)),
                         ("🍺 Beer", date(2026, 3, 17)), ("🍺 Beer", date(2026, 3, 20)), ("☕ Coffee", date(2026, 3, 18))],
                        columns=["tag", "date"])
    groups = [{"name": "🍷 Alcohol", "tags": ["🍷 Wine", "🍺 Beer"], "weights": {"🍺 Beer": 2}}]
    times = goal(type="tag_group", name="🍷 Alcohol", max=2.0)
    days = {**times, "unit": "days"}
    week = (date(2026, 3, 16), date(2026, 3, 23))
    assert goal_amount(times, goal_events(None, times, tags, groups), *week) == 6.0
    # Several drinks on one day are one day, whatever their weight.
    sub = goal_events(None, days, tags, groups)
    assert goal_amount(days, sub, *week) == 2.0
    assert goal_amount(days, sub, *week, now=ts("2026-03-18 12:00")) == 1.0
    wine = goal(type="tag", name="🍷 Wine", unit="days", max=1.0)
    assert goal_amount(wine, goal_events(None, wine, tags), *week) == 1.0
    r = evaluate_goal(events(("Work", "2026-03-10 09:00", "2026-03-10 10:00", "Work")), days,
                      ts("2026-03-24 12:00"), history=4, tags=tags, groups=groups)
    assert r["history"]["value"].tolist() == [1.0, 2.0]
    assert r["streak"] == 2
    # A weight of 0 still means a tag doesn't count.
    no_beer = [{**groups[0], "weights": {"🍺 Beer": 0}}]
    assert goal_amount(days, goal_events(None, days, tags, no_beer), *week) == 1.0
    # No tags at all.
    assert goal_amount(days, goal_events(None, days, tags.iloc[0:0], groups), *week) == 0.0


def test_goals_counting_days_text():
    g = goal(type="tag", name="🧘 Meditation", unit="days", min=5.0)
    assert goal_target_text(g) == "≥ 5 days"
    assert goal_target_text({**g, "min": None, "max": 1.0}) == "≤ 1 day"
    assert (format_goal_amount(g, 1.0), format_goal_amount(g, 3.0)) == ("1 day", "3 days")
    assert goal_status(g, 4.0, 4.0) == ("behind", "⚠️ 1 day to go")
    assert next_goal_status(g, 2.0) == ("behind", "⚠️ 3 days to go")
    # Only tag goals can count days.
    assert goal_target_text(goal(unit="days", min=5.0)) == "≥ 5h"


def test_evaluate_goal_history_and_streak():
    # Sport 2h in each of the 3 weeks before the week of 23 March, then nothing.
    df = events(*[("Run", f"2026-03-{d:02d} 18:00", f"2026-03-{d:02d} 20:00", "Sport") for d in (2, 9, 16)],
                ("Work", "2026-02-16 09:00", "2026-02-16 10:00", "Work"))
    r = evaluate_goal(df, goal(min=2.0), ts("2026-03-25 12:00"), history=6)
    # History starts at the goal calendar's first event, not at the first event of all.
    assert r["history_count"] == 3
    assert r["streak"] == 3
    assert r["done"] == 0.0
    assert r["status"] == "behind"


def test_goal_periods_between_and_longest_run():
    df = events(*[("Run", f"2026-01-{d:02d} 18:00", f"2026-01-{d:02d} 20:00", "Sport") for d in (5, 12, 26)])
    sub = goal_events(df, goal(min=2.0))
    # 1 Jan 2026 is a Thursday: the first complete week starting in the year is 5 Jan.
    periods = goal_periods_between(goal(min=2.0), sub, date(2026, 1, 1), date(2026, 2, 1))
    assert list(periods.index) == [date(2026, 1, 5), date(2026, 1, 12), date(2026, 1, 19), date(2026, 1, 26)]
    assert periods["met"].tolist() == [True, True, False, True]
    assert longest_run(periods["met"]) == 2
    # A span shorter than one complete period has none.
    assert goal_periods_between(goal(min=2.0), sub, date(2026, 1, 6), date(2026, 1, 10)).empty


# --- Search ---

def test_name_matches_ignores_case_and_supports_wildcards():
    names = pd.Series(["Zürich trip", "zurich", "Basel", "Lunch (team)"])
    assert name_matches(names, "z*rich").tolist() == [True, True, False, False]
    assert name_matches(names, "(team)").tolist() == [False, False, False, True]   # not a regex
    assert not name_matches(names, "  ").any()


def test_occurrences_by_period_counts_events_by_start_and_splits_hours():
    df = events(("Gym", "2026-03-16 07:00", "2026-03-16 08:00"),
                ("Gym", "2026-03-22 23:00", "2026-03-23 01:00"),
                ("Gym", "2026-04-08 07:00", "2026-04-08 08:00"))
    out = occurrences_by_period(df, "week", date(2026, 3, 16), date(2026, 4, 5))
    assert out["events"].tolist() == [2, 0, 0]
    assert out["hours"].tolist() == [2.0, 1.0, 0.0]


def test_occurrence_summary():
    df = events(("Dentist", "2026-01-10 09:00", "2026-01-10 10:00"),
                ("Dentist", "2026-04-10 09:00", "2026-04-10 10:00"),
                ("Dentist", "2026-05-10 09:00", "2026-05-10 10:00"),
                ("Dentist", "2026-09-01 09:00", "2026-09-01 10:00"))
    s = occurrence_summary(df, date(2026, 6, 1))
    assert s["last"] == date(2026, 5, 10)
    assert s["next"] == date(2026, 9, 1)
    assert s["days_since"] == 22
    assert s["days"] == 3
    assert s["usual_gap"] == 60   # median of 90 and 30
    assert s["longest_gap"] == 90
    empty = occurrence_summary(df.iloc[0:0], date(2026, 6, 1))
    assert empty["last"] is None and empty["usual_gap"] is None


# --- Keep in touch ---

@pytest.mark.parametrize("every, ago, until, key", [
    (14, None, None, "never"),
    (14, None, 3, "booked"),
    (14, 20, None, "overdue"),
    (14, 20, 2, "overdue_booked"),
    (14, 5, 3, "booked"),
    (14, 5, 12, "late"),
    (14, 11, None, "due_soon"),
    (14, 3, None, "on_track"),
])
def test_keep_in_touch_status(every, ago, until, key):
    assert keep_in_touch_status(every, ago, until)[0] == key


def test_seen_gaps_treat_consecutive_days_as_one_visit():
    days = [date(2026, 3, 1), date(2026, 3, 2), date(2026, 3, 3), date(2026, 3, 13), date(2026, 3, 20)]
    assert seen_gaps(days) == [(10, date(2026, 3, 13)), (7, date(2026, 3, 20))]
    assert usual_gap_days(days) == 8   # median of 10 and 7, rounded
    assert usual_gap_days([date(2026, 3, 1)]) is None
    # Both gaps ended since 1 March, one within 7 days; the current gap
    # (20 -> 31 March) already exceeds 7 days and counts as a miss.
    assert on_time_counts(days, 7, date(2026, 3, 31), date(2026, 3, 1)) == (1, 3)


def test_drop_duplicate_events_keeps_one_copy_per_calendar():
    df = events(
        ("Standup", "2026-03-02 09:00", "2026-03-02 10:00"),
        ("Standup", "2026-03-02 09:00", "2026-03-02 10:00"),  # entered twice
        ("Standup", "2026-03-02 09:00", "2026-03-02 10:00", "Team"),  # other calendar: kept
        ("Standup", "2026-03-02 09:00", "2026-03-02 10:30"),  # different end: kept
        (None, "2026-03-03 08:00", "2026-03-03 17:00"),
        (None, "2026-03-03 08:00", "2026-03-03 17:00"),  # untitled duplicate
    )
    out = drop_duplicate_events(df)
    assert len(out) == 4
    work = out[out["calendar"] == "Work"]
    assert work["duration_hours"].sum() == pytest.approx(1 + 1.5 + 9)
    assert goal_amount({"type": "calendar", "name": "Work"}, work, date(2026, 3, 2), date(2026, 3, 9)) == pytest.approx(11.5)


def test_all_day_mask_uses_the_stored_flag():
    # A 48h on-call shift from 13:00 in winter starts at 12:00 UTC like an
    # all-day event: only the flag from the parser tells them apart.
    df = events(("On call", "2026-01-10 13:00", "2026-01-12 13:00"),
                ("Trip", "2026-01-10 13:00", "2026-01-12 13:00"),
                ("Old row", "2026-01-10 13:00", "2026-01-12 13:00"))
    df["all_day"] = [False, True, float("nan")]  # older cache rows have no flag
    assert all_day_mask(df).tolist() == [False, True, True]
    df["all_day"] = ["False", "True", float("nan")]  # as read back from the CSV
    assert all_day_mask(df).tolist() == [False, True, True]


def test_all_day_events_count_on_their_own_local_days():
    new_year = all_day("Vacation", "2026-12-31", 1)
    assert clip_to_range(new_year, date(2026, 12, 31), date(2026, 12, 31))["duration_hours"].sum() == pytest.approx(24)
    assert clip_to_range(new_year, date(2027, 1, 1), date(2027, 1, 1)).empty
    by_month = hours_by_period(new_year, "month", date(2026, 12, 1), date(2027, 1, 31))["hours"]
    assert by_month.tolist() == pytest.approx([24, 0])
    # A 4-day trip starting the day before the range counts 3 days.
    trip = all_day("Trip", "2026-07-14", 4)
    assert clip_to_range(trip, date(2026, 7, 15), date(2026, 7, 31))["duration_hours"].sum() == pytest.approx(72)


def test_split_by_period_counts_each_week_by_its_own_hours():
    df = events(("Night shift", "2026-03-22 20:00", "2026-03-23 06:00"))  # Sunday into Monday
    out = split_by_period(df, "week", date(2026, 3, 16), date(2026, 3, 29))
    assert out["period_start"].tolist() == [date(2026, 3, 16), date(2026, 3, 23)]
    assert out["duration_hours"].tolist() == pytest.approx([4, 6])
    by_week = hours_by_period(df, "week", date(2026, 3, 16), date(2026, 3, 29))["hours"]
    assert out.groupby("period_start")["duration_hours"].sum().tolist() == pytest.approx(by_week.tolist())


@pytest.mark.parametrize("now, expected", [
    ("2026-10-25 00:07", "2026-10-25 00:15"),  # 02:07 CEST, first pass of the repeated hour
    ("2026-10-25 01:07", "2026-10-25 01:15"),  # 02:07 CET, second pass
    ("2026-06-01 08:15", "2026-06-01 08:15"),  # already on a step
    ("2026-06-01 08:16", "2026-06-01 08:30"),
])
def test_round_up_keeps_the_hour_when_the_clocks_go_back(now, expected):
    from analysis import _round_up
    ts = pd.Timestamp(now, tz="UTC").tz_convert(TZ)
    assert _round_up(ts, 15) == pd.Timestamp(expected, tz="UTC")
