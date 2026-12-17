"""Tests for the CSV event cache in calendar_store.py (in a temporary folder)."""
import pandas as pd
import pytest

import calendar_store as cs


@pytest.fixture
def in_tmp(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    return tmp_path


def feed_rows(content):
    return pd.DataFrame([
        {"calendar": "X", "event_name": e.name, "start": s, "end": en,
         "duration_hours": (en - s).total_seconds() / 3600, "uid": u, "free": False}
        for e, s, en, u in cs.expand_calendar_events(cs.parse_ics(content).events)
    ])


def feed(end, uid_line="UID:4711\n"):
    return ("BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//x//y//EN\nBEGIN:VEVENT\n" + uid_line +
            f"DTSTART:20200101T090000Z\nDTEND:{end}\nSUMMARY:Client work\nEND:VEVENT\nEND:VCALENDAR\n")


def test_old_event_with_a_numeric_uid_is_replaced_not_duplicated(in_tmp):
    url = "https://example.invalid/numeric.ics"
    for end in ("20200101T100000Z", "20200101T120000Z", "20200101T120000Z"):
        cs.update_event_store(url, feed_rows(feed(end)))
    cached = cs.load_cached_events(url)
    assert len(cached) == 1
    assert cached["duration_hours"].tolist() == [3.0]
