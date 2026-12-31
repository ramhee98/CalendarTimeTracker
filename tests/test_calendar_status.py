"""Tests for hidden and deactivated calendars (in a temporary folder)."""
import json

import pandas as pd
import pytest

import calendar_store as cs
import utils

CALENDARS = [
    {"url": "https://x/work.ics", "custom_name": "Work", "category": "Job"},
    {"url": "https://x/old.ics", "custom_name": "Old", "category": "Job", "status": "hidden"},
    {"url": "https://x/gone.ics", "custom_name": "Gone", "category": "Past", "status": "deactivated"},
    {"url": "https://x/tags.ics", "custom_name": "Tags", "type": "tags", "status": "hidden"},
]


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()

    def write(calendars):
        (tmp_path / "calendars.json").write_text(json.dumps({"calendars": calendars}))
        utils.clear_event_caches()

    write(CALENDARS)
    for c in CALENDARS:
        start = pd.Timestamp("2026-01-05 09:00", tz="UTC")
        cs.save_events_to_cache(c["url"], pd.DataFrame([{
            "calendar": c["custom_name"], "event_name": "e", "start": start, "end": start + pd.Timedelta(hours=1),
            "duration_hours": 1.0, "uid": c["url"], "free": False}]))
    return write


def names(calendars):
    return [c["custom_name"] for c in calendars]


def test_only_active_calendars_by_default(config):
    assert names(utils.load_calendar_urls()[0]) == ["Work"]
    assert names(utils.load_calendar_urls(statuses=utils.SYNCED_STATUSES)[0]) == ["Work", "Old", "Tags"]
    assert names(utils.load_calendar_urls(statuses=utils.CALENDAR_STATUSES)[0]) == ["Work", "Old", "Gone", "Tags"]


def test_unknown_status_counts_as_active():
    assert utils.calendar_status_of({"status": "nope"}) == "active"
    assert utils.calendar_status_of({"status": None}) == "active"
    assert utils.calendar_status_of({"status": "Hidden"}) == "hidden"


def test_hiding_keeps_automatic_colors(config):
    plain = [{"url": f"https://x/{i}.ics", "custom_name": str(i)} for i in range(4)]
    config(plain)
    before = {c["custom_name"]: c["color"] for c in utils.load_calendar_urls()[0]}
    config([{**plain[0], "status": "hidden"}] + plain[1:])
    after = {c["custom_name"]: c["color"] for c in utils.load_calendar_urls()[0]}
    assert after == {k: v for k, v in before.items() if k != "0"}


def test_cached_events_only_from_active(config):
    assert {e["calendar_name"] for e in utils.load_all_events_from_cache()[0]} == {"Work"}
    assert utils.load_all_events_from_cache("tags")[0] is None


def test_sync_fetches_hidden_but_not_deactivated(config, monkeypatch):
    fetched = []

    def fake(url, name, **kwargs):
        fetched.append(name)
        return [{"uid": url, "calendar": name}]

    monkeypatch.setattr(utils, "parse_ics_from_url", fake)
    events, _ = utils.load_all_events(sync_all=True)
    assert sorted(fetched) == ["Old", "Tags", "Work"]
    assert {e["calendar_name"] for e in events} == {"Work"}

    fetched.clear()
    monkeypatch.setattr(utils, "fetch_and_parse_ics", fake)
    assert utils.sync_all_calendars_quietly() == []
    assert sorted(fetched) == ["Old", "Tags", "Work"]


def test_goals_pause_with_their_calendars(config):
    goals = [{"type": t, "name": n} for t, n in (
        ("calendar", "Work"), ("calendar", "Old"), ("category", "Job"), ("category", "Past"),
        ("tag", "Coffee"), ("event", "Gym"), ("calendar", "Typo"))]
    active, paused = utils.split_paused_goals(goals)
    assert [g["name"] for g in paused] == ["Old", "Past", "Coffee"]
    assert [g["name"] for g in active] == ["Work", "Job", "Gym", "Typo"]


def test_name_shared_with_active_calendar_is_not_inactive(config):
    config(CALENDARS + [{"url": "https://x/old2.ics", "custom_name": "Old"}])
    assert utils.inactive_calendar_names() == {"Gone", "Tags"}


def test_unnamed_calendar_uses_feed_name(config):
    config([CALENDARS[0], {"url": "https://x/old.ics", "status": "hidden"}])
    assert utils.inactive_calendar_names() == {"Old"}
