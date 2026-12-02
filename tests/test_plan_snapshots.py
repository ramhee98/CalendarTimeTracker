"""Tests for plan snapshots (Planned vs Actual on the Weekly Review)."""
from datetime import date

import pandas as pd

from analysis import planned_hours
from plan_snapshots import first_snapshot, load_plans, plan_as_of, prune_plans, record_plans

TZ = "Europe/Zurich"


def ev(name, start, end, calendar):
    return {"event_name": name, "start": pd.Timestamp(start, tz=TZ), "end": pd.Timestamp(end, tz=TZ),
            "calendar": calendar}


def frame(*rows):
    df = pd.DataFrame(list(rows))
    df["duration_hours"] = (df["end"] - df["start"]).dt.total_seconds() / 3600
    return df


def test_planned_hours_covers_the_weeks_after_today():
    df = frame(ev("Standup", "2026-12-03 09:00", "2026-12-03 10:00", "Work"),     # this week: not a plan
               ev("Workshop", "2026-12-08 09:00", "2026-12-08 12:00", "Work"),
               ev("Dinner", "2026-12-10 19:00", "2026-12-10 21:30", "Social"),
               ev("Trip", "2026-12-21 08:00", "2026-12-21 18:00", "Travel"))
    plan = planned_hours(df, date(2026, 12, 2), weeks_ahead=3)    # a Wednesday
    assert list(plan) == [date(2026, 12, 7), date(2026, 12, 14), date(2026, 12, 21)]
    assert plan[date(2026, 12, 7)] == {"Work": 3.0, "Social": 2.5}
    assert plan[date(2026, 12, 14)] == {}          # nothing booked is recorded too
    assert plan[date(2026, 12, 21)] == {"Travel": 10.0}


def test_plan_as_of_picks_the_latest_snapshot_early_enough():
    plans = {"weeks": {"2026-12-07": {"2026-11-20": {"Work": 10.0}, "2026-11-30": {"Work": 20.0},
                                      "2026-12-06": {"Work": 30.0}, "2026-12-07": {"Work": 99.0}}}}
    week = date(2026, 12, 7)
    assert plan_as_of(plans, week, 0) == (date(2026, 12, 6), {"Work": 30.0})     # before Monday, not on it
    assert plan_as_of(plans, week, 7) == (date(2026, 11, 30), {"Work": 20.0})
    assert plan_as_of(plans, week, 14) == (date(2026, 11, 20), {"Work": 10.0})
    assert plan_as_of(plans, date(2026, 12, 14), 0) == (None, None)
    assert first_snapshot(plans) == date(2026, 11, 20)


def test_prune_keeps_only_snapshots_that_can_be_picked():
    snaps = {f"2026-11-{d:02d}": {"Work": float(d)} for d in range(10, 31)}
    plans = {"weeks": {"2026-11-30": dict(snaps), "2026-12-28": dict(snaps), "2024-01-01": {"2023-12-30": {}}}}
    pruned = prune_plans(plans, date(2026, 12, 2))
    # Started week: just before it, 1 and 2 weeks before.
    assert sorted(pruned["weeks"]["2026-11-30"]) == ["2026-11-16", "2026-11-23", "2026-11-29"]
    # Upcoming weeks keep every snapshot; weeks over 2 years old go.
    assert len(pruned["weeks"]["2026-12-28"]) == len(snaps)
    assert "2024-01-01" not in pruned["weeks"]


def test_record_plans_replaces_the_same_day(tmp_path):
    path = str(tmp_path / "plans.json")
    record_plans({date(2026, 12, 7): {"Work": 5.0}}, date(2026, 12, 2), path)
    record_plans({date(2026, 12, 7): {"Work": 6.0}, date(2026, 12, 14): {}}, date(2026, 12, 2), path)
    record_plans({date(2026, 12, 7): {"Work": 7.0}}, date(2026, 12, 3), path)
    assert load_plans(path)["weeks"] == {"2026-12-07": {"2026-12-02": {"Work": 6.0}, "2026-12-03": {"Work": 7.0}},
                                         "2026-12-14": {"2026-12-02": {}}}
    assert load_plans(str(tmp_path / "missing.json")) == {"weeks": {}}


def test_command_saves_nothing_without_cached_events(monkeypatch, tmp_path):
    import os

    import plan_snapshots
    import utils

    cwd = os.getcwd()
    monkeypatch.setattr(utils, "load_all_events_from_cache", lambda: (None, None))
    monkeypatch.setattr(plan_snapshots, "PLANS_FILE", str(tmp_path / "plans.json"))
    try:
        assert plan_snapshots.main([]) == 1
    finally:
        os.chdir(cwd)
    assert not (tmp_path / "plans.json").exists()


def test_command_log_is_capped(monkeypatch, tmp_path):
    import os

    import plan_snapshots
    import utils

    cwd = os.getcwd()
    log = tmp_path / "plans.log"
    monkeypatch.setattr(utils, "load_all_events_from_cache", lambda: (None, None))
    monkeypatch.setattr(plan_snapshots, "LOG_MAX_BYTES", 500)
    try:
        for _ in range(20):
            assert plan_snapshots.main(["--log", str(log)]) == 1
    finally:
        os.chdir(cwd)
    assert "ERROR No cached events" in log.read_text()
    assert log.stat().st_size <= 500
    assert (tmp_path / "plans.log.1").exists()
    assert not (tmp_path / "plans.log.2").exists()
