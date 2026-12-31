"""
Shared utility functions for CalendarTimeTracker.
This module contains functions that are used by both the main app and the pages.
"""

import inspect
import streamlit as st
import pandas as pd
import requests
from datetime import datetime, date, timedelta, timezone
import os
import json
import colorsys
from urllib.parse import urlparse
import tzlocal
import calendar as cal_module
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from calendar_store import (
    update_event_store, load_cached_events, read_events_csv, get_cache_file_path, expand_calendar_events,
    decode_ics_response, is_free_event, parse_ics,
)


# Full-width Altair charts: st.altair_chart(chart, **CHART_WIDTH). Newer
# Streamlit replaced use_container_width with width="stretch" (as for
# st.dataframe and buttons); older versions only know use_container_width.
CHART_WIDTH = ({"width": "stretch"} if "width" in inspect.signature(st.altair_chart).parameters
               else {"use_container_width": True})


def get_version():
    """Read version from version.txt file"""
    try:
        with open("version.txt", "r") as f:
            return f.read().strip()
    except FileNotFoundError:
        return "Unknown"


@st.cache_data(ttl=3600, show_spinner="Fetching latest version from GitHub...")
def get_latest_github_version():
    """Fetch the latest version from GitHub's version.txt file"""
    try:
        url = "https://raw.githubusercontent.com/ramhee98/CalendarTimeTracker/main/version.txt"
        response = requests.get(url, timeout=3)
        if response.status_code == 200:
            return response.text.strip()
        else:
            return "Unknown"
    except Exception as e:
        print(f"Error fetching GitHub version: {e}")
        return "Unknown"


def ensure_ics_content(content):
    """Raise a readable error if a fetched document is not an iCalendar feed.

    A Google Calendar sharing link (.../calendar/u/0?cid=...) serves the
    Calendar web page rather than the feed, which the ics parser reports as a
    contentline syntax error followed by a wall of HTML.
    """
    if "BEGIN:VCALENDAR" not in content:
        raise ValueError(
            "URL did not return an .ics feed. Use the calendar's "
            "\"Secret address in iCal format\" (.../ical/<id>/public/basic.ics), "
            "not a calendar.google.com/calendar/u/0?cid=... link."
        )


def random_distinct_color(index, total_colors):
    hue = (index / total_colors)  # Distribute hues evenly (0 to 1)
    saturation = 0.7  # Maintain vivid colors
    lightness = 0.5  # Keep the colors neither too dark nor too light
    r, g, b = colorsys.hls_to_rgb(hue, lightness, saturation)
    color = "#{:02x}{:02x}{:02x}".format(int(r * 255), int(g * 255), int(b * 255))
    return color


def fetch_and_parse_ics(url, calendar_name, source="sync"):
    """Fetch an .ics feed, expand its events and merge them into the CSV cache.

    No Streamlit dependencies, so the background refresher can use it too.
    Every fetch is recorded on the Calendar Health page (`source`: "sync",
    "background" or "check"). An HTTP error falls back to the cached events;
    other fetch/parse errors raise and callers decide how to report them.
    """
    from calendar_health import FeedError, check_ics_text, feed_stats, fetch_feed, record_check, record_failure

    try:
        content, meta = fetch_feed(url)
        check_ics_text(content, meta)
    except FeedError as e:
        record_failure(url, calendar_name, e, source)
        if e.kind == "http":
            # Server error: fall back to the cached events for this calendar.
            return load_cached_events(url).to_dict("records")
        if e.kind == "not_ics":
            ensure_ics_content(content)  # raises the existing, more detailed message
        raise

    # Extract calendar name from raw text if not set by calendars file
    if calendar_name == "Unnamed":
        for line in content.splitlines():
            if line.startswith("X-WR-CALNAME:"):
                calendar_name = line.replace("X-WR-CALNAME:", "").strip()
                break

    # Parse using ics
    try:
        ics_cal = parse_ics(content)
    except Exception as e:
        record_failure(url, calendar_name, FeedError("parse", str(e)[:200], meta.get("http_status"), meta.get("ms")),
                       source)
        raise
    events = []
    errors = []
    expanded = expand_calendar_events(ics_cal.events, errors=errors)
    record_check(url, calendar_name, True, meta, feed_stats(expanded, errors), source=source)
    # Expand recurring events into individual occurrences.
    for event, start, end, occ_uid in expanded:
        duration = (end - start).total_seconds() / 3600
        events.append({
            "calendar": calendar_name,
            "event_name": event.name or "Untitled Event",
            "start": start,
            "end": end,
            "duration_hours": duration,
            "uid": occ_uid,
            "free": is_free_event(event),
            "all_day": bool(getattr(event, "all_day", False)),
        })

    new_df = pd.DataFrame(events)
    combined_df = update_event_store(url, new_df)
    return combined_df.to_dict("records")


SYNC_WORKERS = 8  # calendars fetched at the same time


def run_parallel(func, items, workers=SYNC_WORKERS, on_done=None):
    """[func(item) for item in items], run in a thread pool so slow feeds
    download while others are parsed. Results keep the order of `items`; an
    exception raised by `func` is returned in place of its result.
    `on_done(n)` is called in the calling thread after each finished item
    (for progress bars). Called from a Streamlit script, the workers get its
    script context, so st.* calls and st.cache_data work inside `func`."""
    items = list(items)
    if not items:
        return []
    try:
        from streamlit.runtime.scriptrunner import add_script_run_ctx, get_script_run_ctx
        ctx = get_script_run_ctx(suppress_warning=True)
    except Exception:  # never fail a sync over the context
        ctx = None

    def call(item):
        if ctx is not None:
            add_script_run_ctx(threading.current_thread(), ctx)
        try:
            return func(item)
        except Exception as e:
            return e

    results = [None] * len(items)
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(items)))) as pool:
        futures = {pool.submit(call, item): i for i, item in enumerate(items)}
        for n, future in enumerate(as_completed(futures), start=1):
            results[futures[future]] = future.result()
            if on_done:
                on_done(n)
    return results


@st.cache_data(ttl=3600, show_spinner=False)  # Spinner handled manually by callers
def parse_ics_from_url(url, calendar_name):
    try:
        return fetch_and_parse_ics(url, calendar_name)
    except Exception as e:
        # Offline, timeout, SSL, not an .ics feed...: report it, but keep
        # showing the calendar's cached events (as the health banner says)
        # instead of dropping it from every page until the cache expires.
        st.error(f"Error loading {url}: {e}")
        return load_cached_events(url).to_dict("records")


# "status" of a calendar in calendars.json (missing = active). Hidden ones
# keep syncing but are left out of every page; deactivated ones aren't
# fetched either. Both keep their configuration and cached events.
CALENDAR_STATUSES = ("active", "hidden", "deactivated")
SYNCED_STATUSES = ("active", "hidden")


def calendar_status_of(calendar):
    """Status of a calendars.json entry; unknown values count as active."""
    status = str(calendar.get("status") or "active").strip().lower()
    return status if status in CALENDAR_STATUSES else "active"


def load_calendar_urls(calendars_json_file="calendars.json", txt_file="calendars.txt", statuses=("active",)):
    """(calendars, "json" or "txt") from the calendar config, only those with
    one of `statuses`: by default the active ones, which the pages show."""
    try:
        category_colors = {}

        if os.path.exists(calendars_json_file):
            filetype = calendars_json_file
            with open(calendars_json_file, 'r') as file:
                calendar_data = json.load(file)
            calendars = []
            distinct_color_index = 0
            # Tag calendars (type "tags") hold markers like "☕ Coffee", not
            # time blocks. They take no part in colors/categories so adding
            # one doesn't shift the colors of the time calendars.
            # Hues are spread over the calendars without a "color" of their
            # own, so each of them gets a different one.
            total_calendars = max(sum(1 for c in calendar_data['calendars']
                                      if not is_tag_calendar(c) and not c.get("color")), 1)

            for index, calendar in enumerate(calendar_data['calendars']):
                url = calendar["url"]
                custom_name = calendar.get("custom_name", "") or "Unnamed"
                if is_tag_calendar(calendar):
                    calendars.append({"url": url, "custom_name": custom_name, "category": None,
                                      "color": None, "type": "tags", "status": calendar_status_of(calendar)})
                    continue
                category = calendar.get("category", custom_name)
                color_from_json = calendar.get("color")

                if color_from_json:
                    color = color_from_json
                else:
                    color = random_distinct_color(distinct_color_index, total_calendars)
                    distinct_color_index += 1

                calendars.append({
                    "url": url,
                    "custom_name": custom_name,
                    "category": category,
                    "color": color,
                    "type": "time",
                    "status": calendar_status_of(calendar),
                })
            # Filtered last, so hiding a calendar doesn't shift the automatic
            # colors of the others.
            return [c for c in calendars if c["status"] in statuses], "json"

        elif os.path.exists(txt_file):
            filetype = txt_file
            calendars = []
            with open(txt_file, "r", encoding="utf-8") as f:
                entries = []
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        parts = line.split("#")
                        url = parts[0].strip()
                        custom_name = parts[1].strip() if len(parts) > 1 and parts[1].strip() else "Unnamed"
                        entries.append((url, custom_name))
                # One hue per distinct name, counted over the calendars only
                # (not comment or blank lines), so colors don't repeat.
                total_colors = max(len({name for _, name in entries}), 1)
                for url, custom_name in entries:
                    category = custom_name
                    if category not in category_colors:
                        category_colors[category] = random_distinct_color(len(category_colors), total_colors)
                    calendars.append({"url": url, "custom_name": custom_name, "category": category,
                                      "color": category_colors[category], "type": "time", "status": "active"})
            return [c for c in calendars if c["status"] in statuses], "txt"

        return None, None

    except Exception as e:
        st.error(f"An error occurred while loading calendar config {filetype}: {e}")
        return None, None


def is_tag_calendar(calendar):
    """True for calendars configured with "type": "tags" in calendars.json."""
    return str(calendar.get("type", "time")).lower() == "tags"


# All-day overview events of oura-sleep-ical and oura-activity-ical: a
# monthly summary and one activity overview per day. They're informational
# (marked free), but would count as 24 hours of sleep or activity and block
# whole days, so the app leaves them out everywhere (they stay in the cache).
SUMMARY_UID_PREFIXES = ("oura-monthly-summary-", "oura-activity-summary-", "oura-daily-activity-")
# go_to_bed's 15-minute "🛏️ Go to bed" / "⏰ Wake up" events are a plan, not
# time spent: left out of the pages, but used as sleep plan and markers.
PLAN_UID_PREFIXES = ("go-to-bed-",)
NOT_TIME_UID_PREFIXES = SUMMARY_UID_PREFIXES + PLAN_UID_PREFIXES


def drop_summary_events(events, keep_plans=False):
    """`events` (list of dicts) without generated summary events and, unless
    `keep_plans`, without go_to_bed plan events."""
    prefixes = SUMMARY_UID_PREFIXES if keep_plans else NOT_TIME_UID_PREFIXES
    return [e for e in events if not str(e.get("uid") or "").startswith(prefixes)]


def load_all_events(kind="time", sync_all=None, keep_plans=False):
    """Sync calendars and return the events of `kind` ("time" or "tags").

    By default every calendar that isn't deactivated is synced, so a Sync on
    any page also refreshes the others; hidden ones are synced but their
    events aren't returned. With the "sync_scope" setting "page", only
    calendars of `kind` are fetched. `sync_all=True` (Home) always syncs
    every calendar.
    """
    try:
        calendar_data, source_type = load_calendar_urls(statuses=SYNCED_STATUSES)
        if not calendar_data:
            return None, None

        if sync_all is None:
            sync_all = load_app_settings().get("sync_scope", "all") != "page"
        to_sync = [c for c in calendar_data if c["type"] == kind or sync_all]
        fetched = run_parallel(lambda c: parse_ics_from_url(c["url"], c["custom_name"]), to_sync)
        all_events = []
        for calendar_info, events in zip(to_sync, fetched):
            if isinstance(events, Exception):
                raise events
            custom_name = calendar_info["custom_name"]
            category = calendar_info["category"]
            color = calendar_info["color"]
            if calendar_info["type"] != kind or calendar_info["status"] != "active":
                continue
            events = [dict(e) for e in events]  # don't mutate the st.cache_data result
            for event in events:
                event["category"] = category
                # Calendars without a custom_name show the feed's own name
                # (X-WR-CALNAME, stored per event) instead of all "Unnamed".
                event["calendar_name"] = (custom_name if custom_name != "Unnamed"
                                          else event.get("calendar") or "Unnamed")
                event["color"] = color
            all_events.extend(drop_summary_events(events, keep_plans))

        return all_events, source_type
    except Exception as e:
        st.error(f"An error occurred while loading events: {e}")
        return None, None


def _file_signature(path):
    """(mtime_ns, size) of `path`, or None if it doesn't exist. Part of the
    cache keys below, so a sync or import that rewrites a CSV invalidates them."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


@st.cache_data(show_spinner=False, max_entries=8)
def _cached_events_frame(calendars, kind, keep_plans, signatures):
    """Events of `kind` from the CSV cache as one DataFrame, with category,
    calendar name and color. `signatures` (file mtimes and sizes) only serve
    as cache key. Same rows and columns as building a DataFrame from the
    per-calendar records of every cache file, in config order."""
    frames = []
    for calendar_info in calendars:
        if calendar_info["type"] != kind:
            continue
        cached_df = read_events_csv(get_cache_file_path(calendar_info["url"]))
        if cached_df.empty:
            continue
        cached_df["category"] = calendar_info["category"]
        if calendar_info["custom_name"] == "Unnamed" and "calendar" in cached_df:
            # The feed's own name (X-WR-CALNAME), as on Sync.
            cached_df["calendar_name"] = cached_df["calendar"].where(cached_df["calendar"].notna(), "Unnamed")
        else:
            cached_df["calendar_name"] = calendar_info["custom_name"]
        cached_df["color"] = calendar_info["color"]
        prefixes = SUMMARY_UID_PREFIXES if keep_plans else NOT_TIME_UID_PREFIXES
        if "uid" in cached_df:
            # Same rule as drop_summary_events: str(uid or "")
            uids = cached_df["uid"].map(lambda u: str(u or ""))
            cached_df = cached_df[~uids.str.startswith(prefixes)]
        frames.append(cached_df)
    frames = [f for f in frames if not f.empty]
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True, sort=False)


def clear_event_caches():
    """Forget fetched and cached calendar events (after a sync, import or
    calendar config change). Unlike st.cache_data.clear(), keeps unrelated
    cached data such as the GitHub version check."""
    parse_ics_from_url.clear()
    _cached_events_frame.clear()
    with _FRAME_MEMO_LOCK:
        _FRAME_MEMO.clear()


class CachedEvents(list):
    """Event records read from the CSV cache. `cache_key` names exactly the
    data they came from (kind, calendar config, cache file signatures), so
    frames derived from them can be reused across reruns."""
    cache_key = None


# Frames derived from cached events (local times, data-accuracy rules),
# rebuilt otherwise on every rerun. Keys hold everything the frame depends
# on; callers get a copy, so they may change it.
_FRAME_MEMO = OrderedDict()
_FRAME_MEMO_LOCK = threading.Lock()
_FRAME_MEMO_SIZE = 16


def _memo_frame(key, build):
    with _FRAME_MEMO_LOCK:
        df = _FRAME_MEMO.get(key)
        if df is not None:
            _FRAME_MEMO.move_to_end(key)
    if df is None:
        df = build()
        with _FRAME_MEMO_LOCK:
            _FRAME_MEMO[key] = df
            while len(_FRAME_MEMO) > _FRAME_MEMO_SIZE:
                _FRAME_MEMO.popitem(last=False)
    return df.copy()


def _cache_state():
    """Calendar config, signatures of every cache file and the local
    timezone: what frames built from the cache depend on."""
    calendar_data, _ = load_calendar_urls()
    calendar_data = calendar_data or []
    return (
        json.dumps(calendar_data, sort_keys=True),
        tuple(_file_signature(get_cache_file_path(c["url"])) for c in calendar_data),
        str(tzlocal.get_localzone()),
    )


def load_events_frame(kind="time", keep_plans=False):
    """(events DataFrame, source type) of `kind` from the local CSV cache,
    cached until a cache file or the calendar config changes. The DataFrame
    is empty without cached events; source type is None without config."""
    calendar_data, source_type = load_calendar_urls()
    if not calendar_data:
        return pd.DataFrame(), None
    signatures = tuple(_file_signature(get_cache_file_path(c["url"])) for c in calendar_data if c["type"] == kind)
    return _cached_events_frame(calendar_data, kind, keep_plans, signatures), source_type


def load_all_events_from_cache(kind="time", keep_plans=False):
    """Load events of `kind` ("time" or "tags") from the local CSV cache only
    (instant, no network requests)."""
    try:
        calendar_data, _ = load_calendar_urls()
        df, source_type = load_events_frame(kind, keep_plans)
        if source_type is None:
            return None, None
        if df.empty:
            return None, source_type
        events = CachedEvents(df.to_dict("records"))
        events.cache_key = (
            kind, keep_plans, json.dumps(calendar_data, sort_keys=True),
            tuple(_file_signature(get_cache_file_path(c["url"])) for c in calendar_data if c["type"] == kind),
        )
        return events, source_type
    except Exception as e:
        st.error(f"An error occurred while loading cached events: {e}")
        return None, None


def select_month_range(df, months=None):
    """Start/end date pickers. `months` overrides the default range length
    from the Settings page (0 = all data)."""
    min_date = df["start"].min().date()
    max_date = df["start"].max().date()

    now = datetime.now().date()
    # Default range length comes from the Settings page (12 months unless changed)
    if months is None:
        months = load_app_settings().get("default_range_months", 12)
    months = int(months or 0)
    range_start = (pd.Timestamp(now) - pd.DateOffset(months=months)).date() if months else min_date
    # Clamp both defaults into the data range: st.date_input raises if the
    # default lies outside [min_value, max_value], e.g. when all events are
    # older than the range or all in the future.
    default_start = min(max(min_date, range_start), max_date)
    default_end = max(min(max_date, now), min_date)

    st.subheader("Select Date Range")

    col1, col2 = st.columns(2)
    with col1:
        start_date = st.date_input(
            "Start Date",
            value=default_start,
            min_value=min_date,
            max_value=max_date,
            help="Select the start date for filtering events (day & month enabled)",
        )
    with col2:
        end_date = st.date_input(
            "End Date",
            value=default_end,
            min_value=min_date,
            max_value=max_date,
            help="Select the end date for filtering events (day & month enabled)",
        )

    try:
        if start_date > end_date:
            st.warning("Start must be before end.")
            st.stop()
        return start_date, end_date

    except Exception as e:
        st.error(f"Invalid date range: {e}")
        st.stop()


def normalize_time(df, start_col="start", end_col="end", tz="local"):
    df[start_col] = pd.to_datetime(df[start_col], errors="coerce")
    df[end_col] = pd.to_datetime(df[end_col], errors="coerce")

    if tz == "utc":
        df[start_col] = df[start_col].dt.tz_convert("UTC")
        df[end_col] = df[end_col].dt.tz_convert("UTC")
    elif tz == "naive":
        df[start_col] = df[start_col].dt.tz_localize(None)
        df[end_col] = df[end_col].dt.tz_localize(None)
    elif tz == "local":
        local_tz = tzlocal.get_localzone()
        df[start_col] = df[start_col].dt.tz_convert(local_tz)
        df[end_col] = df[end_col].dt.tz_convert(local_tz)
    return df


def normalize_calendar_name(name):
    if name.startswith("[Imported] "):
        return name.replace("[Imported] ", "").strip()
    return name.strip()


def preprocess_dataframe(all_events, select_month_range_func):
    df = pd.DataFrame(all_events)
    df["calendar"] = df["calendar_name"].apply(normalize_calendar_name)
    df = normalize_time(df, tz="local")
    start_date, end_date = select_month_range_func(df)
    df = df[
        ((df["start"].dt.date >= start_date) & (df["start"].dt.date <= end_date)) |
        ((df["end"].dt.date >= start_date) & (df["end"].dt.date <= end_date)) |
        ((df["start"].dt.date <= start_date) & (df["end"].dt.date >= end_date))
    ]
    df["month"] = df["start"].dt.to_period("M")
    df["weekday"] = df["start"].dt.day_name()
    df["hour"] = df["start"].dt.hour
    return df, start_date, end_date


# --- App-wide settings (app_settings.json) ---

APP_SETTINGS_FILE = "app_settings.json"
DEFAULT_APP_SETTINGS = {
    # Goals: how sleep goals estimate nights not recorded yet ("usual",
    # "plan", "plan_wake" or "off", see analysis.SLEEP_ESTIMATES) and which
    # calendar holds the go_to_bed plan ("" = the one with go-to-bed- UIDs).
    "goals_sleep_estimate": "usual",
    "goals_sleep_plan_calendar": "",
    # Goals: sleep goals count time in bed ("in_bed", the sleep events'
    # length) or actual sleep ("asleep", the "Sleep: H:MM" in their titles).
    "goals_sleep_measure": "in_bed",
    # Goals page: default history to evaluate, in weeks for every goal.
    "goals_history_weeks": 12,
    # Goals: Oura activity goals add the average per weekday ("average") or nothing ("off").
    "goals_activity_estimate": "average",
    # "include" counts all-day / multi-day events fully, "awake" only their
    # waking hours, "exclude" drops them.
    "long_events": "include",
    # Events longer than this (hours) count as long even if not all-day.
    "long_event_hours": 16,
    # "awake": hours of night taken out per night of a long event...
    "long_event_night_hours": 8,
    # ...unless the sleep source (Settings → Free slots) recorded that night.
    "long_event_use_sleep": True,
    # Drop events marked as free / available (iCal TRANSP:TRANSPARENT).
    "ignore_free_events": False,
    # Initial "View data by" choice on every page (calendars.json only).
    "default_view": "calendar",
    # Initial length of the date range pickers in months (0 = all data).
    "default_range_months": 12,
    # Tags page: preselected chart labels ("top" = the N most frequent,
    # "fixed" = tags_chart_fixed in that order).
    "tags_chart_mode": "top",
    "tags_chart_top_n": 8,
    "tags_chart_fixed": [],
    # Replace fixed labels without entries in the range by top labels.
    "tags_chart_fill": True,
    # Keep the chart selection when switching view or date range.
    "tags_keep_selection": True,
    # Initial "Show" view: "grouped", "groups" or "tags".
    "tags_default_view": "grouped",
    # Initial "Count per": "Day", "Week" or "Month".
    "tags_default_granularity": "Week",
    # Tags left out of the Tags page entirely.
    "tags_hidden": [],
    # Date range of the Tags page in months (None = use default_range_months, 0 = all data).
    "tags_range_months": None,
    # Tag calendars preselected when there are several (empty = all).
    "tags_default_calendars": [],
    # Merge "☕ Coffee" and "☕️ Coffee" (emoji variation selector, spacing).
    "tags_merge_variants": True,
    # Tags page: averages in the summary table ("day", "week", "month").
    "tags_summary_averages": ["day", "week", "month"],
    # 🔄 Sync Calendars on a page: "all" calendars, or only those the page
    # shows ("page": time calendars on time pages, tag calendars on Tags).
    # Home always syncs all.
    "sync_scope": "all",

    # --- Calendar Health page ---
    "health_fail_threshold": 2,  # failed fetches in a row before a calendar counts as failing
    "health_drop_percent": 50,   # warn when the event count drops by this much (%)
    "health_frozen_days": 45,    # warn when nothing in a feed changed for this long (0 = off)
    "health_slow_seconds": 10,   # warn when a fetch takes longer
    "health_stale_hours": 48,    # warn when a calendar wasn't checked for this long
    "health_banner": True,       # show failing calendars at the top of every page
    "goal_banner": True,         # show goals that are behind at the top of every page (not Home, Goals)

    # --- Free-slot suggestions (Goals page) ---
    # "all": every time calendar blocks (also ones added later); events
    # marked as free only block with slots_free_blocks.
    # "custom": per calendar in slots_calendars ({name: {"block", "free"}});
    # calendars not listed there (added later) follow slots_new_calendars_block.
    "slots_blocking_mode": "all",
    "slots_free_blocks": False,
    "slots_calendars": {},
    "slots_new_calendars_block": True,
    # All-day events (trips, holidays) block the whole day.
    "slots_all_day_blocks": False,
    # Blocked every week; day = Mon..Sun, "Weekdays", "Weekend" or "Every
    # day"; a block whose "to" isn't after "from" runs past midnight.
    "slots_schedule": [{"day": "Every day", "from": "22:00", "to": "07:00", "label": "Night"}],
    # Sleep: "none", "calendar" (events of slots_sleep_calendar) or
    # "markers" (events containing slots_bed_text, ended by slots_wake_text
    # or the fixed slots_wake_times).
    "slots_sleep_mode": "none",
    # Sleep source "calendar_plan": the go_to_bed calendar with the planned
    # nights ("" = every calendar with go-to-bed- UIDs).
    "slots_plan_calendar": "",
    "slots_sleep_calendar": "",
    "slots_marker_calendar": "",  # "" = any calendar
    "slots_bed_text": "going to bed",
    "slots_wake_mode": "event",  # "event" or "fixed"
    "slots_wake_text": "waking up",
    "slots_wake_times": {d: "07:00" for d in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")},
    # Blocked before going to bed (time to do nothing).
    "slots_winddown_minutes": 30,
    # Nights without sleep data use the usual times of the last 4 weeks.
    "slots_sleep_fallback": True,
    "slots_min_minutes": 30,
    "slots_buffer_minutes": 15,
    "slots_max_per_goal": 3,
}


def load_app_settings():
    settings = dict(DEFAULT_APP_SETTINGS)
    try:
        with open(APP_SETTINGS_FILE, "r", encoding="utf-8") as f:
            settings.update(json.load(f))
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return settings


def save_app_settings(settings):
    with open(APP_SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2, sort_keys=True)


def render_accuracy_settings(page_key):
    """Sidebar controls for how all-day / multi-day events are counted.

    The choice is stored in app_settings.json so every page uses the same rule.
    """
    settings = load_app_settings()
    options = list(LONG_EVENT_MODES)
    labels = LONG_EVENT_MODES

    def _save():
        settings["long_events"] = st.session_state[f"{page_key}_long_events"]
        settings["long_event_hours"] = st.session_state[f"{page_key}_long_event_hours"]
        settings["ignore_free_events"] = st.session_state[f"{page_key}_ignore_free"]
        save_app_settings(settings)

    with st.sidebar.expander("⚖️ Data accuracy"):
        st.radio(
            "All-day & multi-day events",
            options,
            index=options.index(settings["long_events"]) if settings["long_events"] in options else 0,
            format_func=labels.get,
            key=f"{page_key}_long_events",
            on_change=_save,
            help="A 3-day trip counts as 72 hours when counted fully, 56 when "
                 "counting waking hours only (its 2 nights taken out; night length and sleep source "
                 "are set in Settings → 📊 Data & display). Exclude them to only "
                 "count timed events.",
        )
        st.number_input(
            "Treat events longer than (hours) as long",
            min_value=1,
            max_value=168,
            value=int(settings["long_event_hours"]),
            step=1,
            key=f"{page_key}_long_event_hours",
            on_change=_save,
        )
        st.checkbox(
            "Ignore events marked as free",
            value=bool(settings.get("ignore_free_events")),
            key=f"{page_key}_ignore_free",
            on_change=_save,
            help="Leave out events whose availability is \"Free\" instead of "
                 "\"Busy\". Sync once after updating so the cache knows which "
                 "events are free.",
        )
    return settings


def drop_free_events(df, settings=None):
    """Drop events marked as free if the user chose to ignore them.

    Events cached before the "free" column existed count as busy.
    """
    settings = settings or load_app_settings()
    if settings.get("ignore_free_events") and not df.empty and "free" in df:
        free = df["free"].map(lambda v: str(v).strip().lower() == "true")
        df = df[~free]
    return df


SLEEP_NAME_WORDS = ("sleep", "schlaf")


def sleep_calendar_names(settings=None):
    """The sleep calendar of Settings → 💡 Free slots, as a set (empty if the
    sleep source isn't a calendar)."""
    settings = load_app_settings() if settings is None else settings
    if settings.get("slots_sleep_mode") in ("calendar", "calendar_plan") and settings.get("slots_sleep_calendar"):
        return {settings["slots_sleep_calendar"]}
    return set()


def sleep_calendar_mask(df, settings=None):
    """True for events of a sleep calendar: the one of Settings → 💡 Free
    slots, or a calendar named like one ("sleep", "schlaf"), as for sleep goals."""
    if df.empty or "calendar" not in df:
        return pd.Series(False, index=df.index)
    names = df["calendar"].map(normalize_calendar_name)
    configured = sleep_calendar_names(settings)
    named = names.str.casefold().str.contains("|".join(SLEEP_NAME_WORDS), regex=True, na=False)
    return names.isin(configured) | named


def long_events_mask(df, settings=None):
    """True for the long events of `df` (all-day events and events longer
    than `long_event_hours`), except sleep calendar events: a 9h night is
    sleep, not a trip, and must not lose its night or be excluded."""
    from analysis import long_event_mask

    settings = load_app_settings() if settings is None else settings
    return long_event_mask(df, settings.get("long_event_hours", 16)) & ~sleep_calendar_mask(df, settings)


LONG_EVENT_MODES = {"include": "Count fully", "awake": "Count waking hours only", "exclude": "Exclude"}


def count_awake_hours(df, settings=None):
    """Count long events by their waking hours only: sets `hours_factor`
    (used by clip_between) and scales `duration_hours`. Recorded sleep comes
    from the sleep source of Settings → 💡 Free slots, read from the cache
    (so it's found even when `df` leaves out the sleep calendar or its
    events are marked free); nights without one take out
    `long_event_night_hours`."""
    from analysis import awake_factors

    settings = load_app_settings() if settings is None else settings
    if df.empty:
        return df
    long_rows = long_events_mask(df, settings)
    if not long_rows.any():
        return df
    pairs = []
    if settings.get("long_event_use_sleep", True):
        markers = settings.get("slots_sleep_mode") == "markers"
        pairs = sleep_pairs(settings, time_events=load_raw_events("time"),
                            tag_events=load_raw_events("tags") if markers else None)
    factors = awake_factors(df[long_rows], float(settings.get("long_event_night_hours", 8)), pairs)
    df = df.copy()
    if "hours_factor" not in df:
        df["hours_factor"] = 1.0
    df.loc[long_rows, "hours_factor"] = df.loc[long_rows, "hours_factor"].fillna(1.0) * factors
    df.loc[long_rows, "duration_hours"] = df.loc[long_rows, "duration_hours"] * factors
    return df


def apply_accuracy_settings(df, settings=None, wake_day=True):
    """Drop long events from `df` if the user chose to exclude them (or count
    only their waking hours), and free events if the user chose to ignore them.

    With `wake_day`, sleep calendar events count as whole nights on their
    wake-up day (`on_wake_day`): their start moves to that midnight, the real
    bedtime stays in `bed_start`. Leave it off where real times matter
    (free slots, Focus)."""
    from analysis import on_wake_day

    settings = settings or load_app_settings()
    df = drop_free_events(df, settings)
    if settings.get("long_events") == "exclude" and not df.empty:
        df = df[~long_events_mask(df, settings)]
    elif settings.get("long_events") == "awake":
        df = count_awake_hours(df, settings)
    if wake_day and not df.empty:
        df = on_wake_day(df, sleep_calendar_mask(df, settings))
    return df


# --- Goals (goals.json) ---

GOALS_FILE = "goals.json"


def _clean_number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if pd.isna(number) else number


def load_goals():
    """Goals as a list of {type, name, period, min, max} dicts, plus
    "unit": "times" for event goals counting events instead of hours, or
    "unit": "days" for tag goals counting days instead of every occurrence.

    type: "calendar", "category", "event" (event names matching `name`
    as on the Search page), "tag" or "tag_group";
    period: "day", "week" or "month".
    """
    from analysis import GOAL_TYPES, PERIODS, TAG_GOAL_TYPES

    try:
        with open(GOALS_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f).get("goals", [])
    except (FileNotFoundError, json.JSONDecodeError, AttributeError):
        return []
    goals = []
    for g in raw:
        goal = {
            "type": g.get("type", "calendar"),
            "name": str(g.get("name", "")).strip(),
            "period": g.get("period", "week"),
            "min": _clean_number(g.get("min")),
            "max": _clean_number(g.get("max")),
        }
        if goal["type"] == "event" and g.get("unit") == "times":
            goal["unit"] = "times"
        elif goal["type"] in TAG_GOAL_TYPES and g.get("unit") == "days":
            goal["unit"] = "days"
        if goal["name"] and goal["type"] in GOAL_TYPES \
                and goal["period"] in PERIODS \
                and (goal["min"] is not None or goal["max"] is not None):
            goals.append(goal)
    return goals


def _shown_names(calendar):
    """Names a calendar's events are shown under: its own, or for unnamed
    calendars the feed's name stored with the cached events."""
    if calendar["custom_name"] != "Unnamed":
        return {normalize_calendar_name(calendar["custom_name"])}
    cached = read_events_csv(get_cache_file_path(calendar["url"]))
    names = cached["calendar"].dropna().unique() if "calendar" in cached else []
    return {normalize_calendar_name(str(n)) for n in names} or {"Unnamed"}


def inactive_calendar_names():
    """Names of hidden and deactivated calendars that no active calendar shares."""
    calendars, _ = load_calendar_urls(statuses=CALENDAR_STATUSES)
    inactive = [c for c in calendars or [] if c["status"] != "active"]
    if not inactive:
        return set()
    active = [c for c in calendars if c["status"] == "active"]
    return set().union(*map(_shown_names, inactive)) - set().union(*map(_shown_names, active))


def split_paused_goals(goals):
    """(active, paused) goals. A goal is paused while every calendar it
    counts is hidden or deactivated: its calendar, all calendars of its
    category, or for tag goals all tag calendars. Otherwise it would look
    like nothing was done."""
    calendars, _ = load_calendar_urls(statuses=CALENDAR_STATUSES)
    calendars = calendars or []
    if all(c["status"] == "active" for c in calendars):
        return list(goals), []
    names = inactive_calendar_names()
    categories = {s: {c["category"] for c in calendars if c["type"] != "tags" and (c["status"] == "active") == s}
                  for s in (True, False)}
    tag_states = [c["status"] == "active" for c in calendars if c["type"] == "tags"]

    def is_paused(goal):
        if goal["type"] == "calendar":
            return goal["name"] in names
        if goal["type"] == "category":
            return goal["name"] in categories[False] - categories[True]
        if goal["type"] in ("tag", "tag_group"):
            return bool(tag_states) and not any(tag_states)
        return False

    return [g for g in goals if not is_paused(g)], [g for g in goals if is_paused(g)]


def load_active_goals():
    """`load_goals` without paused goals (see split_paused_goals)."""
    return split_paused_goals(load_goals())[0]


def save_goals(goals):
    with open(GOALS_FILE, "w", encoding="utf-8") as f:
        json.dump({"goals": goals}, f, indent=2, ensure_ascii=False)


# --- Shared page helpers ---

def load_events_for_page(page_key, kind="time", stop_if_empty=True):
    """Quick Load / Sync buttons plus cache-first loading, as on every page.

    `kind` selects time calendars or tag calendars. Stops the page when no
    events are available (unless `stop_if_empty` is False).
    """
    flag = f"force_refresh_{page_key}"
    render_health_banner()
    if page_key != "goals":
        render_goal_banner()
    _, col2, col3 = st.columns([2, 1, 1])
    with col2:
        if st.button("⚡ Quick Load", help="Load instantly from local cache", key=f"{page_key}_quick"):
            st.session_state[flag] = False
            st.rerun()
    with col3:
        if st.button("🔄 Sync Calendars", help="Fetch latest data from calendar URLs", key=f"{page_key}_sync"):
            clear_event_caches()
            st.session_state[flag] = True
            st.rerun()

    if st.session_state.get(flag, False):
        st.session_state[flag] = False
        with st.spinner("Fetching latest calendar data from URLs..."):
            all_events, source_type = load_all_events(kind)
    else:
        with st.spinner("Loading calendar data from cache..."):
            all_events, source_type = load_all_events_from_cache(kind)
            if not all_events:
                with st.spinner("No cache found, fetching from URLs..."):
                    all_events, source_type = load_all_events(kind)

    if not all_events and stop_if_empty:
        st.warning("No events available.")
        st.stop()
    if kind == "time":
        record_plan_snapshot()
    return all_events, source_type


def events_frame(all_events):
    """DataFrame of event records with display calendar names and local
    times. Reused across reruns for events from the cache."""
    def build():
        from analysis import drop_duplicate_events

        df = pd.DataFrame(all_events)
        df["calendar"] = df["calendar_name"].apply(normalize_calendar_name)
        return drop_duplicate_events(normalize_time(df, tz="local"))

    source = getattr(all_events, "cache_key", None)
    if source is None:
        return build()
    return _memo_frame(("events_frame", source, str(tzlocal.get_localzone())), build)


def build_events_df(all_events, accuracy=None, wake_day=True):
    """Events DataFrame with local times, display calendar names and the
    data-accuracy rule applied (see `apply_accuracy_settings`). Reused
    across reruns for events from the cache while the cache files,
    calendar config and settings stay the same."""
    source = getattr(all_events, "cache_key", None)
    if source is None:
        return apply_accuracy_settings(events_frame(all_events), accuracy, wake_day=wake_day)
    settings = accuracy or load_app_settings()  # as apply_accuracy_settings does
    key = ("events_df", source, _cache_state(), json.dumps(settings, sort_keys=True, default=str), wake_day)
    return _memo_frame(key, lambda: apply_accuracy_settings(events_frame(all_events), settings, wake_day=wake_day))


def default_view_index():
    """Index of the default "View data by" option set on the Settings page."""
    return 1 if load_app_settings().get("default_view") == "category" else 0


def select_group_mode(source_type, key):
    if source_type != "json":
        return "calendar"
    return st.selectbox(
        "View data by",
        options=["calendar", "category"],
        index=default_view_index(),
        format_func=str.title,
        key=key,
    )


GOAL_TYPE_LABELS = {
    "calendar": ("📅", "Calendar"),
    "category": ("🗂️", "Category"),
    "event": ("🔍", "Event name"),
    "tag": ("🏷️", "Tag"),
    "tag_group": ("🔖", "Tag group"),
}


def goal_type_label(goal_type):
    """"📅 Calendar", "🏷️ Tag", ... for a goal type."""
    icon, name = GOAL_TYPE_LABELS.get(goal_type, ("", goal_type))
    return f"{icon} {name}".strip()


def this_period_text(period):
    return "today" if period == "day" else f"this {period}"


def is_sleep_goal(goal, settings=None):
    """Calendar goals for the sleep calendar (Settings → 💡 Free slots) or a
    calendar named like one ("sleep", "schlaf")."""
    if goal.get("type") != "calendar":
        return False
    settings = load_app_settings() if settings is None else settings
    sleep_calendar = settings.get("slots_sleep_calendar") if settings.get("slots_sleep_mode") in (
        "calendar", "calendar_plan") else None
    return goal["name"] == sleep_calendar or any(w in goal["name"].casefold() for w in SLEEP_NAME_WORDS)


def goal_estimate_kind(df, goal, settings=None):
    """How the rest of a goal's period is estimated: "sleep" (usual nights),
    "activity" (usual hours per weekday, for oura-activity-ical calendars)
    or None for goals that only count recorded and booked events."""
    if goal.get("type") != "calendar":
        return None
    if is_sleep_goal(goal, settings):
        return "sleep"
    from analysis import is_oura_activity
    if is_oura_activity(df[df["calendar"] == goal["name"]]):
        return "activity"
    return None


def goal_frame(df, goal, kind, settings=None):
    """`df` as a goal of `kind` counts it: sleep and activity goals count
    only timed events, not the all-day daily and monthly summaries of
    oura-sleep-ical ("💤 Sleep Summary") and oura-activity-ical. With
    "goals_sleep_measure" = "asleep", sleep events count the sleep time of
    their title ("Sleep: 7:17") instead of their time in bed."""
    if kind not in ("sleep", "activity"):
        return df
    from analysis import all_day_mask, asleep_factors, restore_bed_times
    # Real bed and wake-up times for the estimate; goal_counted_frame moves
    # the nights to their wake-up day again for counting.
    df = restore_bed_times(df, df["calendar"] == goal["name"])
    mine = df["calendar"] == goal["name"]
    frame = df[~(mine & all_day_mask(df))]
    settings = load_app_settings() if settings is None else settings
    if kind == "sleep" and settings.get("goals_sleep_measure") == "asleep":
        frame = frame.copy()
        mine = frame["calendar"] == goal["name"]
        if "hours_factor" not in frame:
            frame["hours_factor"] = 1.0
        frame.loc[mine, "hours_factor"] = asleep_factors(frame[mine])
    return frame


def goal_counted_frame(frame, goal, kind):
    """The goal frame as counted for done, booked and history: sleep goals
    count every night on its wake-up day (not split at midnight)."""
    if kind != "sleep" or frame.empty:
        return frame
    from analysis import on_wake_day
    return on_wake_day(frame, frame["calendar"] == goal["name"])


def sleep_plan_for(settings):
    """{night: (bed, wake)} from the go_to_bed calendar (the configured one,
    else every calendar with go-to-bed- UIDs) in the local cache."""
    from analysis import GO_TO_BED_UID_PREFIX, sleep_plan

    events = load_raw_events("time")
    if events.empty or "uid" not in events:
        return {}
    name = settings.get("goals_sleep_plan_calendar") or ""
    if name:
        events = events[events["calendar"] == name]
    else:
        events = events[events["uid"].astype(str).str.startswith(GO_TO_BED_UID_PREFIX)]
    return sleep_plan(events)


def goal_estimate(df, goal, kind, first, end, now, settings=None):
    """Estimated amount not recorded yet for a sleep or activity goal from
    date `first` up to date `end` (exclusive), to add to done + booked.
    `df` is the goal's frame (`goal_frame`). Returns {"hours", "note"} or
    None without past data to estimate from."""
    from analysis import (WEEKDAY_ABBR, expected_daily, expected_sleep, goal_events, local_midnight,
                          sleep_from_calendar, usual_sleep_text)

    settings = load_app_settings() if settings is None else settings
    sub = goal_events(df, goal)
    tz = now.tz
    if kind == "sleep":
        mode = settings.get("goals_sleep_estimate", "usual")
        pairs = sleep_from_calendar(sub)
        if mode == "off" or not pairs:
            return None
        plan = sleep_plan_for(settings) if mode in ("plan", "plan_wake") else {}
        lo, hi = local_midnight(first, tz), local_midnight(end, tz)
        hours, nights = expected_sleep(pairs, lo, hi, now, tz, plan=plan, mode=mode)
        # Nights still to sleep in the period: estimated ones and booked
        # ones whose wake-up is still ahead.
        nights_left = (sum(1 for _, _, wake, _ in nights if wake > now)
                       + sum(1 for _, wake in pairs if wake > now and lo <= wake - pd.Timedelta(microseconds=1) < hi))
        asleep_note = ""
        if settings.get("goals_sleep_measure") == "asleep":
            from analysis import usual_efficiency
            efficiency = usual_efficiency(sub, now)
            hours *= efficiency
            asleep_note = f", counting {efficiency:.0%} of the time in bed as asleep (your usual efficiency)"
        note = ""
        if nights:
            planned = sum(1 for n in nights if n[3] == "plan")
            usual = usual_sleep_text(pairs, now, tz)
            if mode == "plan" and planned:
                parts = [f"{planned} from your bedtime plan"] if planned else []
                if len(nights) > planned:
                    parts.append(f"{len(nights) - planned} from your usual sleep ({usual})")
                how = " and ".join(parts)
            elif mode == "plan_wake" and planned:
                how = (f"from your usual bedtime, with the planned wake-up time for {planned} of them"
                       f" ({usual})")
            elif mode in ("plan", "plan_wake"):
                how = f"no bedtime plan found, so from your usual sleep, {usual}"
            else:
                how = f"from your usual sleep, {usual}"
            note = (f"😴 **{goal['name']}**: {len(nights)} night(s) not recorded yet are estimated (+{hours:.1f}h): "
                    f"{how}{asleep_note}.")
        return {"hours": hours, "note": note, "nights_left": nights_left}
    if kind == "activity":
        if settings.get("goals_activity_estimate", "average") == "off":
            return None
        hours, usual = expected_daily(sub, first, end, now)
        if not usual:
            return None
        days = (end - max(first, now.date())).days
        note = ""
        if days > 0:
            per_day = ", ".join(f"{WEEKDAY_ABBR[wd]} {usual[wd]:.1f}h" for wd in range(7))
            which = (f"all {days} day(s)" if first > now.date()
                     else f"the rest of today and {days - 1} more day(s)")
            note = (f"👟 **{goal['name']}**: {which} are estimated "
                    f"(+{hours:.1f}h) from your average of the last 4 weeks: {per_day}.")
        return {"hours": hours, "note": note}
    return None


def evaluate_goals(df, goals, now, history=12, tags=None, groups=(), history_weeks=None):
    """[(goal, result)] for the current period of every goal, as on the Goals
    page and Home: `evaluate_goal` plus, for sleep and oura-activity-ical
    goals, the estimate of what isn't recorded yet (result["expected"],
    result["estimate_note"]). `history` complete periods are evaluated, or
    with `history_weeks` as many as cover that many weeks for each goal's
    period (84 days, 12 weeks or 3 months for 12 weeks)."""
    from analysis import (estimated_goal_status, evaluate_goal, goal_amount, goal_events, history_periods,
                          next_goal_status, next_period_start)

    settings = load_app_settings()
    results = []
    for goal in goals:
        kind = goal_estimate_kind(df, goal, settings)
        frame = goal_frame(df, goal, kind, settings)
        periods = history if history_weeks is None else history_periods(goal.get("period", "week"), history_weeks)
        counted = goal_counted_frame(frame, goal, kind)
        r = evaluate_goal(counted, goal, now, periods, tags, groups)
        # The next period, for planning: booked so far (plus the estimate
        # for sleep and Oura activity goals).
        first = next_period_start(r["period"], r["period_start"])
        end = next_period_start(r["period"], first)
        tz = df["start"].dt.tz if not df.empty else now.tz
        nxt = {"period_start": first, "period_end": end - timedelta(days=1),
               "booked": goal_amount(goal, goal_events(counted, goal, tags, groups), first, end, tz=tz)}
        if kind:
            est = goal_estimate(frame, goal, kind, first, end, now, settings)
            if est is not None:
                nxt["expected"] = nxt["booked"] + est["hours"]
                nxt["estimate_note"] = est["note"]
        nxt["status"], nxt["status_label"] = next_goal_status(goal, nxt["booked"], nxt.get("expected"))
        r["next"] = nxt
        if kind == "sleep" and settings.get("goals_sleep_measure") == "asleep":
            r["measure"] = "actual sleep"
        if kind:
            est = goal_estimate(frame, goal, kind, r["period_start"], r["period_end"] + timedelta(days=1), now,
                                settings)
            if est is not None:
                r["expected"] = r["booked"] + est["hours"]
                r["status"], r["status_label"] = estimated_goal_status(goal, r["done"], r["expected"])
                r["estimate_note"] = est["note"]
        if kind == "sleep":
            # Nights waking up later in the period; without an estimate,
            # every night after today.
            r["nights_left"] = (est.get("nights_left") if est is not None and "nights_left" in est
                                else max(0, (r["period_end"] - now.date()).days))
        results.append((goal, r))
    return results


def render_goal_progress(goal, result):
    """One progress bar for a goal's current period (Home and Goals page)."""
    from analysis import format_goal_amount, goal_target_text, is_tag_goal

    icon, type_name = GOAL_TYPE_LABELS.get(goal["type"], ("", goal["type"]))
    target = goal["min"] if goal["min"] is not None else goal["max"]
    fraction = min(result["done"] / target, 1.0) if target else 0.0
    if is_tag_goal(goal):
        amounts = f"{format_goal_amount(goal, result['done'])}"
        if result["booked"] != result["done"]:
            amounts += f" ({format_goal_amount(goal, result['booked'])} incl. planned)"
        amounts += " of"
    elif "expected" in result:
        amounts = (f"{format_goal_amount(goal, result['done'])} done, "
                   f"~{format_goal_amount(goal, result['expected'])} expected of")
    else:
        amounts = (f"{format_goal_amount(goal, result['done'])} done, "
                   f"{format_goal_amount(goal, result['booked'])} booked of")
    measure = f", {result['measure']}" if result.get("measure") else ""
    st.progress(
        fraction,
        text=(
            f"{icon} **{goal['name']}** ({type_name.lower()}{measure}) · {amounts} "
            f"{goal_target_text(goal)} {this_period_text(result['period'])}"
            f" — {result['status_label']}"
        ),
    )


def render_next_goal_progress(goal, result):
    """One progress bar for a goal's next period (Goals page, planning view):
    booked so far, or expected for sleep and Oura activity goals."""
    from analysis import format_goal_amount, goal_target_text, is_tag_goal, period_label

    nxt = result["next"]
    icon, type_name = GOAL_TYPE_LABELS.get(goal["type"], ("", goal["type"]))
    target = goal["min"] if goal["min"] is not None else goal["max"]
    amount = nxt.get("expected", nxt["booked"])
    fraction = min(amount / target, 1.0) if target else 0.0
    if "expected" in nxt:
        amounts = (f"{format_goal_amount(goal, nxt['booked'])} booked, "
                   f"~{format_goal_amount(goal, nxt['expected'])} expected of")
    else:
        amounts = f"{format_goal_amount(goal, nxt['booked'])} {'planned' if is_tag_goal(goal) else 'booked'} of"
    measure = f", {result['measure']}" if result.get("measure") else ""
    st.progress(
        fraction,
        text=(
            f"{icon} **{goal['name']}** ({type_name.lower()}{measure}) · {amounts} "
            f"{goal_target_text(goal)} in {period_label(result['period'], nxt['period_start'])}"
            f" — {nxt['status_label']}"
        ),
    )


def load_tag_occurrences():
    """Tag occurrences of all tag calendars from the local cache, with tag
    names as on the Tags page (variants merged, hidden tags left out).

    Used by tag goals. Empty DataFrame when there are no tag events.
    """
    from analysis import TAG_COLUMNS, drop_duplicate_events, drop_tags, merge_tag_variants, tag_occurrences

    df, _ = load_events_frame("tags")
    if df.empty:
        return pd.DataFrame(columns=TAG_COLUMNS)
    df["calendar"] = df["calendar_name"].apply(normalize_calendar_name)
    df = drop_duplicate_events(normalize_time(df, tz="local"))
    occ = tag_occurrences(df)
    settings = load_app_settings()
    if settings.get("tags_merge_variants", True):
        occ = merge_tag_variants(occ)
    return drop_tags(occ, settings.get("tags_hidden", []))


# --- calendars.json editing (Settings page) ---

CALENDARS_JSON = "calendars.json"


def read_calendars_config(path=CALENDARS_JSON):
    """Raw calendars.json content ({"calendars": [...]}, other keys kept)."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {"calendars": []}
    if not isinstance(data, dict) or not isinstance(data.get("calendars"), list):
        raise ValueError(f"{path} must contain an object with a \"calendars\" list")
    return data


def write_file_with_backup(path, text):
    """Write `text` to `path` atomically, keeping the previous version as
    `<path>.bak`."""
    if os.path.exists(path):
        import shutil
        shutil.copy2(path, path + ".bak")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def write_calendars_config(data, path=CALENDARS_JSON):
    """Write calendars.json, keeping the previous version as calendars.json.bak."""
    write_file_with_backup(path, json.dumps(data, indent=4, ensure_ascii=False) + "\n")


# --- Tag groups (tag_groups.json) ---

TAG_GROUPS_FILE = "tag_groups.json"


def _clean_group(group):
    """A valid tag group dict, or None."""
    if not isinstance(group, dict):
        return None
    name = str(group.get("name", "")).strip()
    tags = [str(t) for t in group.get("tags", []) if str(t).strip()]
    keywords = [str(k).strip() for k in group.get("keywords", []) if str(k).strip()]
    if not name or not (tags or keywords):
        return None
    cleaned = {"name": name, "tags": tags, "keywords": keywords}
    weights = {}
    for key, value in (group.get("weights") or {}).items() if isinstance(group.get("weights"), dict) else []:
        try:
            value = float(value)
        except (TypeError, ValueError):
            continue
        if str(key).strip() and value >= 0 and value != 1:
            weights[str(key).strip()] = int(value) if value == int(value) else value
    if weights:
        cleaned["weights"] = weights
    return cleaned


def load_tag_groups():
    """Tag groups as a list of {name, tags, keywords[, weights]} dicts, in
    saved order. `weights` maps a tag, tag name or emoji to how much it
    counts in the group (missing = 1)."""
    try:
        with open(TAG_GROUPS_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f).get("groups", [])
    except (FileNotFoundError, json.JSONDecodeError, AttributeError):
        return []
    return [g for g in (_clean_group(g) for g in raw) if g]


def save_tag_groups(groups):
    with open(TAG_GROUPS_FILE, "w", encoding="utf-8") as f:
        json.dump({"groups": [g for g in (_clean_group(g) for g in groups) if g]},
                  f, indent=2, ensure_ascii=False)


# --- Free-slot suggestions (Goals page, Settings) ---

def load_raw_events(kind="time"):
    """Events of `kind` from the cache with local times and display calendar
    names, without the data-accuracy rules (long and free events kept).
    Reused across reruns while the cache files stay the same."""
    def build():
        df, _ = load_events_frame(kind, keep_plans=True)
        if df.empty:
            return pd.DataFrame(columns=["calendar", "event_name", "start", "end", "free"])
        from analysis import drop_duplicate_events

        df["calendar"] = df["calendar_name"].apply(normalize_calendar_name)
        return drop_duplicate_events(normalize_time(df, tz="local"))

    return _memo_frame(("raw_events", kind, _cache_state()), build)


def slot_block_rule(settings):
    """Function calendar name -> None (doesn't block), "busy" (only events
    marked busy) or "all" (events marked as free block too)."""
    if settings.get("slots_blocking_mode", "all") != "custom":
        rule = "all" if settings.get("slots_free_blocks") else "busy"
        return lambda calendar: rule
    per_calendar = settings.get("slots_calendars", {})
    new_rule = "busy" if settings.get("slots_new_calendars_block", True) else None

    def rule_for(calendar):
        cfg = per_calendar.get(calendar)
        if cfg is None:
            return new_rule
        if not cfg.get("block"):
            return None
        return "all" if cfg.get("free") else "busy"
    return rule_for


def sleep_pairs(settings, time_events=None, tag_events=None):
    """(bed, wake) pairs from the configured sleep source, [] if none."""
    from analysis import sleep_from_calendar, sleep_from_markers

    mode = settings.get("slots_sleep_mode", "none")
    if mode not in ("calendar", "calendar_plan", "markers"):
        return []
    frames = [f for f in (time_events, tag_events) if f is not None and not f.empty]
    if not frames:
        return []
    events = pd.concat([f[["calendar", "event_name", "start", "end"]] for f in frames], ignore_index=True)
    if mode in ("calendar", "calendar_plan"):
        return sleep_from_calendar(events[events["calendar"] == settings.get("slots_sleep_calendar")])
    marker_calendar = settings.get("slots_marker_calendar") or ""
    if marker_calendar:
        events = events[events["calendar"] == marker_calendar]
    fixed = settings.get("slots_wake_mode") == "fixed"
    return sleep_from_markers(
        events,
        settings.get("slots_bed_text", ""),
        wake_text=None if fixed else settings.get("slots_wake_text"),
        wake_times=settings.get("slots_wake_times") if fixed else None,
        tz=events["start"].dt.tz,
    )


def slot_parts(settings, now, time_events=None, tag_events=None, buffer_minutes=None):
    """The pieces of blocked time for the free-slot settings, as functions
    of (lo, hi): {"busy": events of blocking calendars (widened by the
    buffer), "off": weekly blocked times + sleep, "nights": (night, bed,
    wake, source) rows for display}. `buffer_minutes` overrides the setting."""
    from analysis import (GO_TO_BED_UID_PREFIX, busy_intervals, merge_intervals, schedule_intervals, sleep_intervals,
                          sleep_pair_index, sleep_plan, usual_sleep)

    time_events = load_raw_events("time") if time_events is None else time_events
    if "uid" in time_events:
        # go_to_bed's plan events are never busy (pages leave them out too).
        time_events = time_events[~time_events["uid"].astype(str).str.startswith(PLAN_UID_PREFIXES)]
    mode = settings.get("slots_sleep_mode", "none")
    needs_tags = mode in ("calendar", "calendar_plan", "markers")
    if tag_events is None and needs_tags:
        tag_events = load_raw_events("tags")
    tz = now.tz
    base_rule = slot_block_rule(settings)
    sleep_calendar = settings.get("slots_sleep_calendar") if mode in ("calendar", "calendar_plan") else None
    # Sleep comes from the raw cache: pages leave out go_to_bed's plan
    # events, which are the markers or the plan here.
    sleep_events = load_raw_events("time") if mode != "none" else time_events.iloc[0:0]
    plan, plan_calendars = {}, set()
    if mode == "calendar_plan" and not sleep_events.empty:
        name = settings.get("slots_plan_calendar") or ""
        if name:
            plan_events = sleep_events[sleep_events["calendar"] == name]
        elif "uid" in sleep_events:
            plan_events = sleep_events[sleep_events["uid"].astype(str).str.startswith(GO_TO_BED_UID_PREFIX)]
        else:
            plan_events = sleep_events.iloc[0:0]
        plan = sleep_plan(plan_events)
        plan_calendars = set(plan_events["calendar"].unique())

    def rule_for(calendar):
        # The sleep calendar is sleep (with its wind-down), and the bedtime
        # plan's markers are a plan, so neither is busy time.
        if (sleep_calendar and calendar == sleep_calendar) or calendar in plan_calendars:
            return None
        return base_rule(calendar)

    pairs = sleep_pairs(settings, sleep_events, tag_events)
    fixed_wake = settings.get("slots_wake_times") if (
        settings.get("slots_sleep_mode") == "markers" and settings.get("slots_wake_mode") == "fixed") else None
    buffer = settings.get("slots_buffer_minutes", 0) if buffer_minutes is None else buffer_minutes

    fallback = settings.get("slots_sleep_fallback", True)
    prepared = {}

    def sleep_for(lo, hi):
        if settings.get("slots_sleep_mode", "none") == "none":
            return [], []
        if not prepared:
            # Same for every (lo, hi), e.g. each day on the Focus page.
            prepared["usual"] = usual_sleep(pairs, now, tz=tz) if fallback else {}
            prepared["index"] = sleep_pair_index(pairs)
        return sleep_intervals(pairs, lo, hi, tz, now, settings.get("slots_winddown_minutes", 0),
                               fallback, fixed_wake, plan=plan, usual=prepared["usual"], index=prepared["index"])

    return {
        "busy": lambda lo, hi: busy_intervals(time_events, lo, hi, rule_for,
                                              settings.get("slots_all_day_blocks", False), buffer),
        "off": lambda lo, hi: merge_intervals(schedule_intervals(lo, hi, settings.get("slots_schedule", []), tz)
                                              + sleep_for(lo, hi)[0]),
        "nights": lambda lo, hi: sleep_for(lo, hi)[1],
        "rule_for": rule_for,
    }


def slot_blocker(settings, now, time_events=None, tag_events=None):
    """(blocked_for, sleep_nights_for) for the free-slot settings.

    blocked_for(lo, hi) -> merged blocked intervals; sleep_nights_for(lo, hi)
    -> (night, bed, wake, source) rows for display.
    """
    from analysis import merge_intervals

    parts = slot_parts(settings, now, time_events, tag_events)
    return (lambda lo, hi: merge_intervals(parts["busy"](lo, hi) + parts["off"](lo, hi))), parts["nights"]


# --- Calendar health (Calendar Health page, banner) ---

def health_thresholds(settings=None):
    settings = settings or load_app_settings()
    return {
        "fail_threshold": int(settings.get("health_fail_threshold", 2)),
        "drop_percent": float(settings.get("health_drop_percent", 50)),
        "frozen_days": int(settings.get("health_frozen_days", 45)),
        "slow_seconds": float(settings.get("health_slow_seconds", 10)),
        "stale_hours": float(settings.get("health_stale_hours", 48)),
    }


def calendar_health_rows(settings=None):
    """(calendar info, status) for every calendar that isn't deactivated, in config order."""
    from calendar_health import calendar_status, load_health
    from calendar_store import hash_url

    calendars, _ = load_calendar_urls(statuses=SYNCED_STATUSES)
    data = load_health()["calendars"]
    thresholds = health_thresholds(settings)
    return [(c, calendar_status(data.get(hash_url(c["url"]), {}).get("checks", []), thresholds=thresholds))
            for c in (calendars or [])]


def render_health_banner():
    """A warning at the top of a page when calendars are failing."""
    settings = load_app_settings()
    if not settings.get("health_banner", True):
        return
    try:
        failing = [c["custom_name"] for c, status in calendar_health_rows(settings) if status["level"] == "failing"]
    except Exception:
        return  # never break a page over the health banner
    if failing:
        names = ", ".join(failing[:3]) + (f" and {len(failing) - 3} more" if len(failing) > 3 else "")
        st.warning(f"🩺 {len(failing)} calendar(s) can't be fetched: {names}. Their cached events are still "
                   "used. Details on the Calendar Health page.")


def sync_all_calendars_quietly(source="background"):
    """Fetch every calendar that isn't deactivated into the CSV cache without Streamlit
    (scheduled `plan_snapshots.py --sync`). Returns the names that failed."""
    calendar_data, _ = load_calendar_urls(statuses=SYNCED_STATUSES)
    calendars = calendar_data or []

    def fetch(c):
        fetch_and_parse_ics(c["url"], c["custom_name"] or "Unnamed", source=source)

    results = run_parallel(fetch, calendars)
    return [c["custom_name"] or "Unnamed" for c, r in zip(calendars, results) if isinstance(r, Exception)]


_PLAN_SNAPSHOT_KEY = None


def record_plan_snapshot():
    """Save what's booked per calendar for the next 4 weeks as today's plan
    (plan_snapshots), once a day and again whenever the cache changed (after
    a sync), for Planned vs Actual on the Weekly Review."""
    global _PLAN_SNAPSHOT_KEY
    from analysis import planned_hours
    from plan_snapshots import record_plans

    try:
        today = date.today()
        key = (today, _cache_state())
        if key == _PLAN_SNAPSHOT_KEY:
            return
        events, _ = load_all_events_from_cache()
        if events:
            record_plans(planned_hours(build_events_df(events), today), today)
        _PLAN_SNAPSHOT_KEY = key
    except Exception as e:
        print(f"[CalendarTimeTracker] Could not save the plan snapshot: {e}")


# Goals that are behind show up in the banner once this much of their
# period is left, so it doesn't nag on Monday morning.
GOAL_BANNER_WHEN_LEFT = {"day": pd.Timedelta(hours=10), "week": pd.Timedelta(days=4),
                         "month": pd.Timedelta(days=10)}
_GOAL_BANNER_MEMO = {}


def goals_behind(now=None):
    """[(goal, result, time left)] for goals with a Min that are behind in
    their current period even with booked (or for sleep and Oura activity,
    expected) events, late enough in it (GOAL_BANNER_WHEN_LEFT)."""
    from analysis import is_tag_goal, local_midnight

    goals = load_active_goals()
    if not any(g["min"] is not None for g in goals):
        return []
    events, _ = load_all_events_from_cache()
    if not events:
        return []
    df = build_events_df(events)
    if df.empty:
        return []
    tz = df["start"].dt.tz
    now = pd.Timestamp.now(tz=tz) if now is None else now
    has_tags = any(is_tag_goal(g) for g in goals)
    results = evaluate_goals(df, goals, now, history=0, tags=load_tag_occurrences() if has_tags else None,
                             groups=load_tag_groups() if has_tags else ())
    behind = []
    for goal, r in results:
        if r["status"] != "behind" or goal["min"] is None:
            continue
        if r.get("nights_left") == 0:
            continue  # sleep goal: no night left to catch up in
        left = local_midnight(r["period_end"] + timedelta(days=1), tz) - now
        if left <= GOAL_BANNER_WHEN_LEFT[r["period"]]:
            behind.append((goal, r, left))
    return behind


def _goals_behind_cached():
    """`goals_behind`, reused across reruns and pages for 10 minutes while
    the cache, goals, tag groups and settings stay the same."""
    key = (_cache_state(), json.dumps(load_goals(), sort_keys=True),
           json.dumps(load_app_settings(), sort_keys=True, default=str),
           json.dumps(load_tag_groups(), sort_keys=True, default=str),
           pd.Timestamp.now().floor("10min"))
    if key not in _GOAL_BANNER_MEMO:
        _GOAL_BANNER_MEMO.clear()
        _GOAL_BANNER_MEMO[key] = goals_behind()
    return _GOAL_BANNER_MEMO[key]


def nights_left_text(nights):
    """"3 nights left" (sleep goals: nights still to sleep in the period)."""
    return f"{nights} night{'s' if nights != 1 else ''} left"


def time_left_text(left):
    """"5h left" within a day, else "3 days left" (today counting as one)."""
    if left < pd.Timedelta(days=1):
        hours = max(1, int(-(-left.total_seconds() // 3600)))
        return f"{hours}h left"
    days = left.days + (1 if left.seconds else 0)
    return f"{days} day{'s' if days != 1 else ''} left"


def render_goal_banner():
    """A reminder at the top of a page when goals are behind late in their
    period (Settings → 📊 Data & display). Not shown on Home and Goals,
    which show every goal anyway."""
    if not load_app_settings().get("goal_banner", True):
        return
    try:
        behind = _goals_behind_cached()
    except Exception:
        return  # never break a page over the goal banner
    if not behind:
        return
    from analysis import format_goal_amount

    parts = []
    for goal, r, left in behind:
        amount = r.get("expected", r["booked"])
        icon = GOAL_TYPE_LABELS.get(goal["type"], ("", ""))[0]
        approx = "~" if "expected" in r else ""  # sleep and Oura activity: estimated
        parts.append(f"{icon} **{goal['name']}** {approx}{format_goal_amount(goal, goal['min'] - amount)} short "
                     f"{this_period_text(r['period'])} "
                     f"({nights_left_text(r['nights_left']) if 'nights_left' in r else time_left_text(left)})")
    st.warning(f"🎯 {len(behind)} goal{'s are' if len(behind) != 1 else ' is'} behind, even with what's booked: "
               + "; ".join(parts) + ". Free slots to catch up are on the Goals page.")


SORT_KEY_PREFIX = "__key__"


def sort_key_col(column):
    """Name of the hidden column holding the sort value for `column`, see sortable_table."""
    return SORT_KEY_PREFIX + column


def _plain_cell_text(v):
    if v is None or (not isinstance(v, (list, tuple, set, dict)) and pd.isna(v)):
        return ""
    if isinstance(v, float):
        return f"{v:.4f}".rstrip("0").rstrip(".")
    return str(v)


def sortable_table(df):
    """Make text columns like '10 days ago' or '+12%' sort by their number.

    Every column `C` with a companion column `sort_key_col(C)` (numbers, timestamps
    or None) gets the companion's values as data, so clicking the header in
    st.dataframe sorts by them, while each cell still shows its original text.
    The companion columns are dropped. Returns a pandas Styler (or df unchanged
    when it has no companion columns). Meant for small tables: the text is set
    per cell. The Styler's text replaces column_config number formats, so don't
    rely on NumberColumn(format=...) for other columns of the same table.
    """
    key_cols = [c for c in df.columns if isinstance(c, str) and c.startswith(SORT_KEY_PREFIX)]
    if not key_cols:
        return df
    df = df.reset_index(drop=True)
    raw = df.drop(columns=key_cols)
    texts = {}
    for key_col in key_cols:
        col = key_col[len(SORT_KEY_PREFIX):]
        keys = pd.Series(df[key_col].tolist(), dtype=object)
        present = keys.dropna()
        if len(present) and present.map(lambda v: isinstance(v, (datetime, date))).all():
            keys = pd.to_datetime(keys, utc=any(getattr(v, "tzinfo", None) for v in present))
        else:
            keys = pd.to_numeric(keys, errors="coerce").astype(float)
        texts[col] = df[col].tolist()
        raw[col] = keys.values
    styler = raw.style
    # Streamlit shows the Styler's text for every cell (and skips column_config
    # number formats), so plain columns get a neutral format instead of pandas'
    # six decimals.
    plain = [c for c in raw.columns if c not in texts]
    if plain:
        styler.format(_plain_cell_text, subset=plain)
    for col, col_texts in texts.items():
        for i, text in enumerate(col_texts):
            shown = "" if text is None or (isinstance(text, float) and pd.isna(text)) else str(text)
            styler.format(lambda _v, t=shown: t, subset=pd.IndexSlice[[i], [col]])
    return styler
