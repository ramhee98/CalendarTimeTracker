import streamlit as st
import pandas as pd
from datetime import datetime, timezone, date, timedelta
from collections import defaultdict
import re
import json
import os
import requests
import calendar
from calendar_store import load_cached_events, update_event_store, expand_calendar_events, decode_ics_response, is_free_event, parse_ics
from analysis import KEEP_IN_TOUCH_ORDER, keep_in_touch_status, on_time_counts, seen_gaps, usual_gap_days
from utils import load_calendar_urls as load_config_calendars, inactive_calendar_names, clear_event_caches, NOT_TIME_UID_PREFIXES, select_month_range, normalize_time, ensure_ics_content, drop_free_events, count_awake_hours, load_app_settings, render_health_banner, run_parallel, sort_key_col, sortable_table, render_goal_banner
from calendar_health import FeedError, check_ics_text, feed_stats, fetch_feed, record_check, record_failure

st.set_page_config(page_title="Social Time Analysis", layout="wide")
st.title("👥 Social Time Analysis")
render_health_banner()
render_goal_banner()
st.caption("Analyze who you spend the most time with")

# --- Settings file management ---
SETTINGS_FILE = "social_analysis_settings.json"

def load_settings():
    """Load settings from JSON file, validating types and filling missing keys."""
    default_settings = {
        "known_people": [],
        "exclude_patterns": [],
        "hide_from_discover": [],
        "selected_calendars": [],
        "ignore_partial_names": True,
        "match_calendar_names": True,
        # Keep in touch: {primary name: {"every_days": N}}
        "people_goals": {},
    }
    if not os.path.exists(SETTINGS_FILE):
        return default_settings
    try:
        with open(SETTINGS_FILE, 'r') as f:
            loaded = json.load(f)
    except Exception as e:
        st.error(f"Error loading settings: {e}")
        return default_settings

    if not isinstance(loaded, dict):
        st.warning("Settings file did not contain an object; falling back to defaults.")
        return default_settings

    merged = dict(default_settings)
    for key, default_value in default_settings.items():
        if key not in loaded:
            continue
        value = loaded[key]
        # Drop values whose type does not match the default; this prevents a
        # corrupted entry (e.g. a string where a list is expected) from
        # propagating into downstream code.
        if not isinstance(value, type(default_value)):
            st.warning(
                f"Settings key '{key}' has unexpected type "
                f"{type(value).__name__}; using default."
            )
            continue
        merged[key] = value
    return merged

def save_settings(settings):
    """Save settings to JSON file."""
    try:
        with open(SETTINGS_FILE, 'w') as f:
            json.dump(settings, f, indent=2)
        return True
    except Exception as e:
        st.error(f"Error saving settings: {e}")
        return False

# Initialize session state
if "settings" not in st.session_state:
    st.session_state.settings = load_settings()

# Initialize events cache in session state
if "loaded_events" not in st.session_state:
    st.session_state.loaded_events = []

# --- Calendar loading functions ---
def load_calendar_urls():
    """Time calendars from calendars.json or calendars.txt, as on the other
    pages. Tag calendars (type "tags", e.g. Oura tags) hold markers, not
    meetings, so they're left out."""
    calendars, _ = load_config_calendars()
    return [c for c in calendars or [] if c["type"] != "tags"]

def load_events_from_cache(url, calendar_name):
    """Load events from local CSV cache (instant, no network)."""
    cached_df = load_cached_events(url)
    if cached_df.empty:
        return []
    
    if "uid" in cached_df:
        cached_df = cached_df[~cached_df["uid"].astype(str).str.startswith(NOT_TIME_UID_PREFIXES)]
    if cached_df.empty:
        return []
    # CSV uses 'event_name', Social Analysis uses 'title'
    title_col = "event_name" if "event_name" in cached_df else "title" if "title" in cached_df else None
    titles = cached_df[title_col].astype(object) if title_col else pd.Series("", index=cached_df.index, dtype=object)
    events = pd.DataFrame({
        "calendar": calendar_name,
        "title": titles.where(titles.notna(), ""),
        "start": cached_df["start"],
        "end": cached_df["end"],
        "duration_hours": cached_df["duration_hours"],
        "free": cached_df["free"] if "free" in cached_df else False,
    })
    return events.to_dict("records")

def fetch_calendar_events(url, calendar_name):
    """Fetch and parse events from a calendar URL and update CSV cache."""
    try:
        try:
            content, meta = fetch_feed(url)
            check_ics_text(content, meta)
        except FeedError as e:
            record_failure(url, calendar_name, e)
            if e.kind == "http":
                # Server error: fall back to the cached events.
                return load_events_from_cache(url, calendar_name)
            if e.kind == "not_ics":
                ensure_ics_content(content)  # raises the more detailed message
            raise

        try:
            cal = parse_ics(content)
        except Exception as e:
            record_failure(url, calendar_name, FeedError("parse", str(e)[:200], meta.get("http_status"), meta.get("ms")))
            raise
        events_for_cache = []  # For updating CSV cache
        errors = []
        expanded = expand_calendar_events(cal.events, errors=errors)
        record_check(url, calendar_name, True, meta, feed_stats(expanded, errors))

        # Expand recurring events into individual occurrences.
        for event, start, end, occ_uid in expanded:
            events_for_cache.append({
                "calendar": calendar_name,
                "event_name": event.name or "",
                "start": start,
                "end": end,
                "duration_hours": (end - start).total_seconds() / 3600,
                "uid": occ_uid,
                "free": is_free_event(event),
                "all_day": bool(getattr(event, "all_day", False)),
            })

        # Update the shared CSV cache so other pages benefit. An empty feed
        # leaves the cache untouched.
        if events_for_cache:
            update_event_store(url, pd.DataFrame(events_for_cache))

        # Return the merged cache, not just the feed, so Sync shows the same
        # history (events older than the feed serves) as Quick Load.
        return load_events_from_cache(url, calendar_name)
    except Exception as e:
        # Offline or a broken feed: report it, but keep the cached events.
        st.error(f"Error loading {calendar_name}: {e}")
        return load_events_from_cache(url, calendar_name)

# --- Analysis functions ---
def parse_person_entry(entry):
    """Parse a person entry that may contain aliases.
    
    Format: 'PrimaryName, Alias1, Alias2...' (comma-separated)
    Returns: (primary_name, [all_names_including_primary])
    """
    parts = [p.strip() for p in entry.split(',') if p.strip()]
    if not parts:
        return None, []
    primary = parts[0]
    all_names = parts  # All parts are valid names to match
    return primary, all_names

def build_name_pattern(name_lower):
    """Build a search pattern for a name/alias.

    ``\\b`` only marks a boundary next to a word character, so a purely
    symbolic alias such as an emoji ("❤️") could never match. Apply the
    boundary only on the sides where the name actually starts/ends with a
    word character.
    """
    escaped = re.escape(name_lower)
    prefix = r'\b' if re.match(r'\w', name_lower) else ''
    suffix = r'\b' if re.search(r'\w$', name_lower) else ''
    return prefix + escaped + suffix

def people_matching_calendar(calendar_name, known_people):
    """Return the known-people entries a calendar is named after.

    A calendar dedicated to one person (e.g. one named "Elena") should count
    towards them regardless of what the individual event titles say. The
    calendar name is compared against the primary name and every alias.
    """
    if not isinstance(calendar_name, str):
        return []
    calendar_lower = calendar_name.strip().lower()
    if not calendar_lower:
        return []

    matches = []
    for person_entry in known_people:
        _, all_names = parse_person_entry(person_entry)
        if any(name.strip().lower() == calendar_lower for name in all_names):
            matches.append(person_entry)
    return matches

def compile_people_patterns(known_people):
    """[(person entry, compiled pattern)] matching any of a person's names
    (primary or aliases), in known_people order. People without a name are
    left out."""
    compiled = []
    for person_entry in known_people:
        primary_name, all_names = parse_person_entry(person_entry)
        if not primary_name:
            continue
        pattern = "|".join(f"(?:{build_name_pattern(name.lower())})" for name in all_names)
        compiled.append((person_entry, re.compile(pattern)))
    return compiled


def extract_people_from_title(title, known_people, ignore_partial_names=False, compiled=None):
    """Extract people mentioned in an event title.
    
    known_people entries can contain aliases: 'Niclas Nic' means both
    'Niclas' and 'Nic' refer to the same person (displayed as 'Niclas').
    `compiled` (compile_people_patterns(known_people)) saves compiling the
    patterns again for every title.
    """
    title_lower = title.lower()
    found_people = []
    
    for person_entry, pattern in (compiled if compiled is not None else compile_people_patterns(known_people)):
        # A match of any of the names (primary or aliases) counts
        if pattern.search(title_lower):
            # Use the full entry as the key (to keep aliases grouped)
            if person_entry not in found_people:
                found_people.append(person_entry)
    
    # Filter out partial names if a longer name containing them is also found
    if ignore_partial_names and len(found_people) > 1:
        filtered_people = []
        for person_entry in found_people:
            _, all_names = parse_person_entry(person_entry)
            # Check if any of this person's names is part of another found person's names
            is_partial = False
            for other_entry in found_people:
                if person_entry == other_entry:
                    continue
                _, other_names = parse_person_entry(other_entry)
                for name in all_names:
                    name_lower = name.lower()
                    for other_name in other_names:
                        other_lower = other_name.lower()
                        # Check if this name is a part of a multi-word other name
                        if ' ' in other_entry.lower() and name_lower in other_entry.lower().split():
                            is_partial = True
                            break
                    if is_partial:
                        break
                if is_partial:
                    break
            if not is_partial:
                filtered_people.append(person_entry)
        return filtered_people
    
    return found_people

def get_display_name(person_entry, include_aliases=False):
    """Get the display name from a person entry.
    
    If include_aliases=True, returns 'Primary (Alias1, Alias2)' format.
    """
    primary, all_names = parse_person_entry(person_entry)
    if not primary:
        return person_entry
    
    if include_aliases and len(all_names) > 1:
        aliases = all_names[1:]  # Everything after the primary name
        return f"{primary} ({', '.join(aliases)})"
    
    return primary

def should_exclude(title, exclude_patterns):
    """Check if an event should be excluded."""
    if not isinstance(title, str):
        return False  # Can't match patterns on non-string titles
    title_lower = title.lower()
    for pattern in exclude_patterns:
        pattern_lower = pattern.lower().strip()
        if not pattern_lower:
            continue
        if pattern_lower in title_lower:
            return True
    return False

def format_gap(hours_val):
    """Format a time gap (given in hours) showing hours with days in parentheses, e.g. '55h (2.3 days)'."""
    if hours_val is None:
        return None
    days_val = hours_val / 24
    return f"{round(hours_val)}h ({round(days_val, 1)} days)"

def format_hours_span(hours):
    """'45 min' under an hour, otherwise rounded hours like '3h'."""
    if hours < 1:
        return f"{max(1, round(hours * 60))} min"
    return f"{round(hours)}h"

def format_days_ago(days, hours=None):
    """Human-readable 'x days ago' for a non-negative day count; for today,
    'xh ago' (or 'now' while the event is still running) when hours are given."""
    if days is None:
        return None
    if days == 0:
        if hours is not None:
            return "now" if hours <= 0 else f"{format_hours_span(hours)} ago"
        return "today"
    if days == 1:
        return "yesterday"
    return f"{days} days ago"

def span_hours(days, hours=None):
    """Sort value in hours for format_days_ago / format_days_until text."""
    if days is None:
        return None
    return hours if hours is not None else days * 24

def format_days_until(days, hours=None):
    """Human-readable 'in x days' for a non-negative day count; for today,
    'in xh' when hours are given."""
    if days is None:
        return None
    if days == 0:
        if hours is not None:
            return f"in {format_hours_span(hours)}"
        return "today"
    if days == 1:
        return "tomorrow"
    return f"in {days} days"

def is_all_day_event(start, end):
    """Heuristic: all-day events are stored as whole days anchored at midnight
    UTC (older cache entries) or noon UTC (see expand_event_occurrences)."""
    s, e = start.tz_convert("UTC"), end.tz_convert("UTC")
    duration = e - s
    return (
        duration >= pd.Timedelta(days=1)
        and duration % pd.Timedelta(days=1) == pd.Timedelta(0)
        and s.time() == e.time()
        and s.minute == 0 and s.second == 0
        and s.hour in (0, 12)
    )

def event_day_span(start, end):
    """Return (first_date, last_date) of the calendar days an event covers.

    All-day events have an exclusive end date (a Jul 25-30 trip ends Jul 31),
    and a timed event ending exactly at midnight doesn't cover the next day.
    """
    if is_all_day_event(start, end):
        return start.tz_convert("UTC").date(), end.tz_convert("UTC").date() - timedelta(days=1)
    last = (end - pd.Timedelta(microseconds=1)).date() if end > start else start.date()
    return start.date(), last

def format_event_when(evt):
    """'2026-07-25' for single-day events, '2026-07-25 → 2026-07-30' otherwise."""
    first, last = event_day_span(evt['date'], evt['end'])
    if first == last:
        return first.strftime('%Y-%m-%d')
    return f"{first.strftime('%Y-%m-%d')} → {last.strftime('%Y-%m-%d')} ({(last - first).days + 1} days)"

def last_seen_of(person_events, now):
    """(last seen date, days ago, hours ago) from a person's events: the last
    day covered by an event that has already started, capped at today (an
    ongoing multi-day event = today). Hours ago only when seen today at a
    set time (0 while that event is still running)."""
    today = now.normalize()
    past_days = [min(event_day_span(evt['date'], evt['end'])[1], today.date())
                 for evt in person_events if evt['date'] <= now]
    last_seen_dt = max(past_days) if past_days else None
    days_ago = (today.date() - last_seen_dt).days if last_seen_dt is not None else None
    hours_ago = None
    if days_ago == 0:
        ends = [min(evt['end'], now) for evt in person_events
                if evt['date'] <= now and not is_all_day_event(evt['date'], evt['end'])]
        last_end = max(ends) if ends else None
        if last_end is not None and last_end.date() == today.date():
            hours_ago = (now - last_end).total_seconds() / 3600
    return last_seen_dt, days_ago, hours_ago


def next_of(upcoming, now):
    """(next start, days until, hours until) of the earliest upcoming event;
    hours only when it's today at a set time."""
    today = now.normalize()
    next_evt = min(upcoming, key=lambda e: e['date']) if upcoming else None
    if next_evt is None:
        return None, None, None
    next_dt = next_evt['date']
    days_until = (next_dt.normalize() - today).days
    hours_until = None
    if days_until == 0 and not is_all_day_event(next_evt['date'], next_evt['end']):
        hours_until = (next_dt - now).total_seconds() / 3600
    return next_dt, days_until, hours_until


def seen_dates_of(person_events, now):
    """Every day a person was seen: all days covered by their past events
    (a 3-day trip = 3 days), up to today."""
    today = now.normalize().date()
    days = set()
    for evt in person_events:
        if evt['date'] > now:
            continue
        first, last = event_day_span(evt['date'], evt['end'])
        d = first
        while d <= min(last, today):
            days.add(d)
            d += timedelta(days=1)
    return days


def person_key(entry):
    """The primary name of a known_people entry, as people goals store it."""
    return (parse_person_entry(entry)[0] or "").strip()


def analyze_time_with_people(df, known_people, exclude_patterns, ignore_partial_names=False,
                             match_calendar_names=False):
    """Analyze time spent with each person."""
    time_per_person = defaultdict(float)
    events_per_person = defaultdict(list)
    compiled = compile_people_patterns(known_people)
    calendar_people = {}  # calendar name -> people_matching_calendar()

    n = len(df)
    calendars = df['calendar'] if 'calendar' in df else ['Unknown'] * n
    full_durations = df['full_duration_hours'] if 'full_duration_hours' in df else [None] * n
    for title, start, end, duration, calendar_name, full_duration in zip(
            df['title'], df['start'], df['end'], df['duration_hours'], calendars, full_durations):
        if not isinstance(title, str):
            title = str(title) if pd.notna(title) else ""
        
        # Skip excluded events
        if should_exclude(title, exclude_patterns):
            continue
        
        people = extract_people_from_title(title, known_people, ignore_partial_names, compiled)

        if match_calendar_names:
            # Every event of a calendar named after someone counts towards
            # them. Skip anyone the title already matched, otherwise the
            # event would be added to their total twice.
            if calendar_name not in calendar_people:
                calendar_people[calendar_name] = people_matching_calendar(calendar_name, known_people)
            for person in calendar_people[calendar_name]:
                if person not in people:
                    people.append(person)

        for person in people:
            time_per_person[person] += duration
            events_per_person[person].append({
                'title': title,
                'date': start,
                'end': end,
                'duration': duration,
                # Unclipped length, for display when the event extends past the range
                'full_duration': duration if full_duration is None else full_duration,
                'calendar': calendar_name
            })
    
    return time_per_person, events_per_person

def find_potential_names(df, exclude_patterns, min_occurrences=2):
    """Find potential names in event titles."""
    word_counts = defaultdict(int)
    title_examples = defaultdict(list)
    
    for title in df['title']:
        if should_exclude(title, exclude_patterns):
            continue
        
        # Split on common separators
        words = re.split(r'[\s,;:&+/]+', title)
        for word in words:
            word_clean = word.strip().lower()
            # Filter likely names (reasonable length, alphabetic)
            if len(word_clean) >= 2 and word_clean.isalpha():
                word_counts[word_clean] += 1
                if len(title_examples[word_clean]) < 3:
                    title_examples[word_clean].append(title)
    
    # Return words that appear multiple times
    potential = {word: {"count": count, "examples": title_examples[word]} 
                 for word, count in word_counts.items() 
                 if count >= min_occurrences}
    return dict(sorted(potential.items(), key=lambda x: x[1]["count"], reverse=True))

KEEP_IN_TOUCH_ICONS = {"overdue": "⚠️", "late": "⚠️", "due_soon": "⏳", "overdue_booked": "🗓️",
                       "never": "❔", "booked": "🗓️", "on_track": "✅"}


def keep_in_touch_label(key, due_in, next_text):
    """Readable status of `keep_in_touch_status`."""
    icon = KEEP_IN_TOUCH_ICONS[key]
    if key == "overdue":
        return f"{icon} overdue by {-due_in} day{'s' if due_in != -1 else ''}"
    if key == "overdue_booked":
        return f"{icon} overdue by {-due_in} day{'s' if due_in != -1 else ''}, booked {next_text}"
    if key == "late":
        return f"{icon} next meeting {next_text}, after the due date"
    if key == "due_soon":
        return f"{icon} due {'today' if due_in == 0 else 'tomorrow' if due_in == 1 else f'in {due_in} days'}"
    if key == "booked":
        return f"{icon} booked {next_text}"
    if key == "never":
        return f"{icon} never seen"
    return f"{icon} on track (due in {due_in} days)"


def render_keep_in_touch(df, known_people, exclude_patterns, ignore_partial_names, match_calendar_names):
    """👥 Keep in touch: who you want to see at least every N days, who's
    overdue, due soon or booked. Uses all loaded events, not the date range."""
    st.subheader("👥 Keep in touch")
    for msg in st.session_state.pop("kit_flash", []):
        st.success(msg)
    now = pd.Timestamp.now(tz=df['start'].dt.tz)
    today = now.normalize().date()
    _, past_per_person = analyze_time_with_people(
        df[df['start'] <= now], known_people, exclude_patterns, ignore_partial_names, match_calendar_names)
    _, upcoming_per_person = analyze_time_with_people(
        df[df['start'] > now], known_people, exclude_patterns, ignore_partial_names, match_calendar_names)

    goals = st.session_state.settings.get("people_goals", {})
    goals_by_key = {k.casefold(): v for k, v in goals.items()}
    people = sorted(known_people, key=lambda e: person_key(e).casefold())
    info = {}
    for entry in people:
        events = past_per_person.get(entry, [])
        seen = seen_dates_of(events, now)
        info[entry] = {
            "last": last_seen_of(events, now),
            "next": next_of(upcoming_per_person.get(entry, []), now),
            "seen": seen,
            "usual": usual_gap_days(seen),
            # Visits in the last 6 months, for suggesting targets only for
            # people you currently see regularly.
            "recent_visits": 1 + len([g for g, end in seen_gaps(seen) if end >= today - timedelta(days=182)])
            if any(d >= today - timedelta(days=182) for d in seen) else 0,
        }

    rows = []
    windows = [today - timedelta(days=d) for d in (91, 182, 365)]  # 3, 6 and 12 months
    for entry in people:
        goal = goals_by_key.get(person_key(entry).casefold())
        if not goal:
            continue
        every = int(goal["every_days"])
        last_dt, days_ago, hours_ago = info[entry]["last"]
        next_dt, days_until, hours_until = info[entry]["next"]
        next_text = format_days_until(days_until, hours_until) if next_dt is not None else None
        key, due_in = keep_in_touch_status(every, days_ago, days_until)
        counts = [on_time_counts(info[entry]["seen"], every, today, since) for since in windows]
        usual = info[entry]["usual"]
        rows.append({
            "_order": (KEEP_IN_TOUCH_ORDER.index(key), due_in if due_in is not None else 0),
            "Person": get_display_name(entry).title(),
            "Target": f"every {every} day{'s' if every != 1 else ''}",
            sort_key_col("Target"): every,
            "Last seen": format_days_ago(days_ago, hours_ago) if last_dt is not None else "never",
            sort_key_col("Last seen"): span_hours(days_ago, hours_ago) if last_dt is not None else None,
            "Next": next_text or "—",
            sort_key_col("Next"): span_hours(days_until, hours_until) if next_dt is not None else None,
            "Status": keep_in_touch_label(key, due_in, next_text),
            sort_key_col("Status"): KEEP_IN_TOUCH_ORDER.index(key) * 100000 + (due_in if due_in is not None else 0),
            "On time 3 · 6 · 12 mo": " · ".join(f"{ok}/{n}" if n else "—" for ok, n in counts),
            # Sorted by the longest window that has visits (12 months, else 6, else 3).
            sort_key_col("On time 3 · 6 · 12 mo"): next((ok / n for ok, n in reversed(counts) if n), None),
            "Usually": f"every {usual} days" if usual else "—",
            sort_key_col("Usually"): usual or None,
        })

    if rows:
        table = pd.DataFrame(sorted(rows, key=lambda r: r["_order"])).drop(columns="_order")
        overdue = [r["Person"] for r in sorted(rows, key=lambda r: r["_order"]) if r["Status"].startswith("⚠️ overdue")]
        if overdue:
            more = f" and {len(overdue) - 8} more" if len(overdue) > 8 else ""
            st.warning(f"Overdue: {', '.join(overdue[:8])}{more}")
        st.dataframe(sortable_table(table), width="stretch", hide_index=True, column_config={
            "On time 3 · 6 · 12 mo": st.column_config.Column(
                "On time 3 · 6 · 12 mo",
                help="Gaps between visits in the last 3, 6 and 12 months that stayed within the target, "
                                       "plus the current gap if it's already too long. Consecutive days count "
                                       "as one visit."),
            "Usually": st.column_config.Column(
                "Usually", help="Your median gap between visits so far"),
        })
        st.caption("Uses all loaded events of the selected calendars, not just the date range below. "
                   "Due soon = 75% of the target has passed with nothing booked before the due date.")
    else:
        st.caption("No targets yet: open ✏️ Edit targets below to set how often you want to see someone, "
                   "e.g. every 14 days, and see who's overdue.")

    # --- Edit targets ---
    version = st.session_state.setdefault("kit_version", 0)
    draft = st.session_state.setdefault(
        "kit_draft", {person_key(e): (goals_by_key.get(person_key(e).casefold()) or {}).get("every_days")
                      for e in people})
    with st.expander("✏️ Edit targets"):
        st.caption("At least every how many days you want to see each person. Leave empty for no target.")
        editor_df = pd.DataFrame([{
            "Person": person_key(e),
            "Every (days)": draft.get(person_key(e)),
            "Usually": info[e]["usual"] or None,
        } for e in people]).astype({"Every (days)": "float", "Usually": "float"})
        edited = st.data_editor(
            editor_df, hide_index=True, width="stretch", key=f"kit_editor_{version}",
            disabled=["Person", "Usually"],
            column_config={"Every (days)": st.column_config.NumberColumn(
                "Every (days)", min_value=1, max_value=365, step=1, format="%d"),
                "Usually": st.column_config.NumberColumn("Usually", format="every %d days")},
        )
        c1, c2 = st.columns(2)
        if c1.button("💡 Suggest from history",
                     help="Fill empty targets with your usual gap, for people you've seen on at least "
                          "3 separate visits in the last 6 months"):
            current = {r["Person"]: (None if pd.isna(r["Every (days)"]) else int(r["Every (days)"]))
                       for _, r in edited.iterrows()}
            for e in people:
                k = person_key(e)
                if current.get(k) is None and info[e]["usual"] and info[e]["recent_visits"] >= 3:
                    current[k] = info[e]["usual"]
            st.session_state.kit_draft = current
            st.session_state.kit_version = version + 1
            st.rerun()
        if c2.button("💾 Save targets", type="primary"):
            new_goals = {k: v for k, v in goals.items()
                         if k.casefold() not in {person_key(e).casefold() for e in people}}
            for _, r in edited.iterrows():
                if not pd.isna(r["Every (days)"]):
                    new_goals[r["Person"]] = {"every_days": int(r["Every (days)"])}
            st.session_state.settings["people_goals"] = new_goals
            if save_settings(st.session_state.settings):
                st.session_state.pop("kit_draft", None)
                st.session_state.kit_version = version + 1
                count = len([v for k, v in new_goals.items()
                             if k.casefold() in {person_key(e).casefold() for e in people}])
                st.session_state.kit_flash = [f"Saved targets for {count} people."]
                st.rerun()


# --- UI Layout ---

# Sidebar for settings
with st.sidebar:
    st.header("⚙️ Settings")
    
    # --- Known People Management ---
    st.subheader("👤 Known People")
    st.caption("Names to track (one per line). Add aliases with comma: 'Niclas, Nic'")
    
    known_people_text = st.text_area(
        "People to track",
        value="\n".join(sorted(st.session_state.settings.get("known_people", []), key=str.lower)),
        height=150,
        key="known_people_input",
        label_visibility="collapsed"
    )
    
    # --- Exclude Patterns Management ---
    st.subheader("🚫 Exclude Patterns")
    st.caption("Event titles containing these will be excluded")
    
    exclude_patterns_text = st.text_area(
        "Patterns to exclude",
        value="\n".join(sorted(st.session_state.settings.get("exclude_patterns", []), key=str.lower)),
        height=100,
        key="exclude_patterns_input",
        label_visibility="collapsed"
    )
    
    # --- Hide from Discover Management ---
    st.subheader("👁️ Hide from Discover")
    st.caption("Words to hide from discovery (not excluded from analysis)")
    
    hide_from_discover_text = st.text_area(
        "Words to hide",
        value="\n".join(sorted(st.session_state.settings.get("hide_from_discover", []), key=str.lower)),
        height=100,
        key="hide_from_discover_input",
        label_visibility="collapsed"
    )
    
    # --- Ignore Partial Names Setting ---
    st.subheader("🔤 Name Matching")
    ignore_partial_names = st.checkbox(
        "Ignore partial names",
        value=st.session_state.settings.get("ignore_partial_names", True),
        help="If 'john doe' and 'john' are both tracked, events with 'john doe' won't count for 'john'",
        key="ignore_partial_names_input"
    )
    match_calendar_names = st.checkbox(
        "Count calendars named after a person",
        value=st.session_state.settings.get("match_calendar_names", True),
        help="If a calendar's name matches a tracked person (or one of their aliases), every event in it counts towards them - events whose title also names them are still counted once",
        key="match_calendar_names_input"
    )
    
    # Save button
    if st.button("💾 Save Settings", width="stretch"):
        # Parse the text areas into lists
        new_known_people = [p.strip() for p in known_people_text.split("\n") if p.strip()]
        new_exclude_patterns = [p.strip() for p in exclude_patterns_text.split("\n") if p.strip()]
        new_hide_from_discover = [p.strip() for p in hide_from_discover_text.split("\n") if p.strip()]
        
        st.session_state.settings["known_people"] = new_known_people
        st.session_state.settings["exclude_patterns"] = new_exclude_patterns
        st.session_state.settings["hide_from_discover"] = new_hide_from_discover
        st.session_state.settings["ignore_partial_names"] = ignore_partial_names
        st.session_state.settings["match_calendar_names"] = match_calendar_names
        
        if save_settings(st.session_state.settings):
            st.success("Settings saved!")
            st.rerun()

# --- Main content ---

# Data source selection
st.subheader("📅 Select Calendars")

calendars = load_calendar_urls()

if not calendars:
    st.warning("No calendars configured in calendars.json or calendars.txt")
else:
    # Filter to show only calendars (optionally filter by category)
    calendar_options = {f"{c.get('custom_name', 'Unnamed')}": c for c in calendars}
    
    selected_calendar_names = st.multiselect(
        "Select calendars to analyze",
        options=list(calendar_options.keys()),
        # Drop saved calendars that are no longer configured (renamed or
        # removed); st.multiselect raises on defaults missing from options.
        default=[
            name for name in st.session_state.settings.get("selected_calendars", [])
            if name in calendar_options
        ],
        help="Select one or more calendars"
    )
    
    # Save selected calendars to settings
    # (hidden and deactivated ones stay selected for when they're active again)
    saved_selection = st.session_state.settings.get("selected_calendars", [])
    inactive_names = inactive_calendar_names()
    new_selection = selected_calendar_names + [
        n for n in saved_selection if n in inactive_names and n not in calendar_options]
    if new_selection != saved_selection:
        st.session_state.settings["selected_calendars"] = new_selection
        save_settings(st.session_state.settings)
    
    # Auto-load from cache on page load if calendars selected and no events loaded
    if selected_calendar_names and not st.session_state.loaded_events:
        loaded_events = []
        for name in selected_calendar_names:
            cal_config = calendar_options[name]
            events = load_events_from_cache(cal_config["url"], name)
            loaded_events.extend(events)
        if loaded_events:
            st.session_state.loaded_events = loaded_events
    
    col1, col2, col3 = st.columns([2, 1, 1])
    with col2:
        if selected_calendar_names and st.button("⚡ Quick Load selected", help="Load selected calendars instantly from local cache"):
            loaded_events = []
            for name in selected_calendar_names:
                cal_config = calendar_options[name]
                events = load_events_from_cache(cal_config["url"], name)
                loaded_events.extend(events)
            
            if loaded_events:
                st.session_state.loaded_events = loaded_events
                st.success(f"Loaded {len(loaded_events)} events from cache")
            else:
                st.warning("No cached data found. Click 'Sync Calendars' to fetch data.")
    
    with col3:
        if selected_calendar_names and st.button("🔄 Sync selected Calendars", help="Fetch latest data from selected calendar URLs"):
            with st.spinner("Fetching calendar data from URLs..."):
                loaded_events = []
                fetched = run_parallel(
                    lambda name: fetch_calendar_events(calendar_options[name]["url"], name), selected_calendar_names
                )
                for events in fetched:
                    if isinstance(events, Exception):
                        raise events
                    loaded_events.extend(events)
                
                if loaded_events:
                    st.session_state.loaded_events = loaded_events
                    # Clear Streamlit cache so other pages see fresh data
                    clear_event_caches()
                    st.success(f"Synced {len(loaded_events)} events from {len(selected_calendar_names)} calendar(s)")

# Use events from session state
all_events = st.session_state.loaded_events

# --- Analysis Section ---
if all_events:
    df = pd.DataFrame(all_events)
    # Convert UTC timestamps to local time so date filtering, "Last Seen" and
    # cadence match the other pages (which all normalize to local time).
    df = normalize_time(df, tz="local")
    # The same event entered twice in one calendar counts once, as on the
    # other pages (analysis.drop_duplicate_events).
    df = df.drop_duplicates([c for c in ("calendar", "title", "start", "end") if c in df])
    df = drop_free_events(df)
    # Trips and other long events count only their waking hours if chosen
    # (Settings → 📊 Data & display). They're never excluded here, so "Last
    # Seen" still knows about them.
    if load_app_settings().get("long_events") == "awake":
        df = count_awake_hours(df)

    # Check for "Busy" events
    unique_titles = df['title'].unique()
    busy_only = len(unique_titles) == 1 and unique_titles[0].lower() == 'busy'
    
    if busy_only:
        st.error("""
        ⚠️ **All events are titled 'Busy'**
        
        This means you're using a public calendar URL. To see actual event names:
        1. **Export your calendar** as .ics file from Google Calendar settings, OR
        2. Use your **secret calendar URL** (found in Google Calendar settings)
        """)
    else:
        st.divider()
        
        # Date range selection (shared utility)
        start_date, end_date = select_month_range(df)

        # Inclusive filter to capture events that start, end, or span the range
        mask = (
            ((df['start'].dt.date >= start_date) & (df['start'].dt.date <= end_date)) |
            ((df['end'].dt.date >= start_date) & (df['end'].dt.date <= end_date)) |
            ((df['start'].dt.date <= start_date) & (df['end'].dt.date >= end_date))
        )
        df_filtered = df[mask]

        # Clip durations to the selected range so a multi-day event that
        # straddles the boundary only counts its in-range hours (same as the
        # Home page). Events with no in-range time (e.g. an all-day event whose
        # exclusive end falls on the range's first day) are dropped.
        df_people = df_filtered.copy()
        tz = df['start'].dt.tz
        period_start = pd.Timestamp(start_date).tz_localize(tz, nonexistent="shift_forward", ambiguous="NaT")
        period_end = pd.Timestamp(end_date + timedelta(days=1)).tz_localize(tz, nonexistent="shift_forward", ambiguous="NaT")
        df_people['full_duration_hours'] = df_people['duration_hours']
        if pd.notna(period_start) and pd.notna(period_end):
            in_range = (
                df_people['end'].clip(upper=period_end) - df_people['start'].clip(lower=period_start)
            ).dt.total_seconds() / 3600
            df_people['duration_hours'] = in_range.clip(lower=0)
            if 'hours_factor' in df_people:
                df_people['duration_hours'] *= df_people['hours_factor'].fillna(1.0)
            df_people = df_people[(df_people['duration_hours'] > 0) | (df_people['full_duration_hours'] == 0)]

        st.info(f"Analyzing {len(df_filtered)} events from {start_date} to {end_date}")        
        # Get current settings
        known_people = st.session_state.settings.get("known_people", [])
        exclude_patterns = st.session_state.settings.get("exclude_patterns", [])
        hide_from_discover = st.session_state.settings.get("hide_from_discover", [])
        ignore_partial_names = st.session_state.settings.get("ignore_partial_names", True)
        match_calendar_names = st.session_state.settings.get("match_calendar_names", True)
        
        if known_people:
            render_keep_in_touch(df, known_people, exclude_patterns, ignore_partial_names, match_calendar_names)
            st.divider()

        # Time Spent with People section
        st.subheader("⏱️ Time Spent with People")
        
        if not known_people:
            st.warning("Add people to track in the sidebar settings")
        else:
            time_per_person, events_per_person = analyze_time_with_people(
                df_people, known_people, exclude_patterns, ignore_partial_names,
                match_calendar_names
            )
            
            if not time_per_person:
                st.info("No matches found. Check your known people list or try different names.")
            else:
                now = pd.Timestamp.now(tz=df['start'].dt.tz)
                today = now.normalize()
                # Upcoming events come from all loaded events (not just the selected
                # range), so "Next" works even when the range ends this month.
                _, upcoming_per_person = analyze_time_with_people(
                    df[df['start'] > now], known_people, exclude_patterns, ignore_partial_names,
                    match_calendar_names
                )

                # Create a dataframe for display
                results = []
                last_seen_by_person = {}
                next_by_person = {}
                for person, hours in sorted(time_per_person.items(), key=lambda x: x[1], reverse=True):
                    event_count = len(events_per_person[person])
                    person_events = events_per_person[person]
                    last_seen_dt, days_ago, hours_ago = last_seen_of(person_events, now)
                    next_dt, days_until, hours_until = next_of(upcoming_per_person.get(person, []), now)
                    last_seen_by_person[person] = (last_seen_dt, days_ago, hours_ago)
                    next_by_person[person] = (next_dt, days_until, hours_until)
                    # Calculate median duration
                    durations = [evt['duration'] for evt in person_events]
                    median_duration = sorted(durations)[len(durations) // 2] if durations else 0
                    # Calculate cadence: time between consecutive events (in hours)
                    event_times = sorted({evt['date'] for evt in person_events})
                    gaps_hours = [(event_times[i + 1] - event_times[i]).total_seconds() / 3600
                                  for i in range(len(event_times) - 1)]
                    if gaps_hours:
                        gaps_series = pd.Series(gaps_hours)
                        avg_between = gaps_series.mean()
                        min_between = gaps_series.min()
                        q1_between = gaps_series.quantile(0.25)
                        median_between = gaps_series.quantile(0.5)
                        q3_between = gaps_series.quantile(0.75)
                        max_between = gaps_series.max()
                    else:
                        avg_between = min_between = q1_between = None
                        median_between = q3_between = max_between = None
                    display_name = get_display_name(person, include_aliases=True)
                    results.append({
                        "Person": display_name.title(),
                        "Last Seen": format_days_ago(days_ago, hours_ago),
                        sort_key_col("Last Seen"): span_hours(days_ago, hours_ago),
                        "Next": format_days_until(days_until, hours_until),
                        sort_key_col("Next"): span_hours(days_until, hours_until),
                        "Hours": round(hours, 1),
                        "Events": event_count,
                        "Avg Hours/Event": round(hours / event_count, 1) if event_count > 0 else 0,
                        "Median Hours/Event": round(median_duration, 1),
                        "Avg Between": format_gap(avg_between),
                        sort_key_col("Avg Between"): avg_between,
                        "Min Between": format_gap(min_between),
                        sort_key_col("Min Between"): min_between,
                        "Q1 Between": format_gap(q1_between),
                        sort_key_col("Q1 Between"): q1_between,
                        "Median Between": format_gap(median_between),
                        sort_key_col("Median Between"): median_between,
                        "Q3 Between": format_gap(q3_between),
                        sort_key_col("Q3 Between"): q3_between,
                        "Max Between": format_gap(max_between),
                        sort_key_col("Max Between"): max_between,
                    })
                
                results_df = pd.DataFrame(results)
                
                # Bar chart
                st.bar_chart(results_df.set_index("Person")["Hours"])
                
                # Table
                st.dataframe(
                    sortable_table(results_df),
                    width="stretch",
                    hide_index=True,
                    column_config={
                        "Last Seen": st.column_config.Column(
                            "Last Seen",
                            help="Time since the most recent past event in the selected range "
                                 "(in hours when it was today)",
                        ),
                        "Next": st.column_config.Column(
                            "Next",
                            help="Time until the next scheduled event, any future date "
                                 "(in hours when it's today)",
                        ),
                    },
                )
                
                # Expandable details per person
                st.subheader("📋 Event Details")
                for person in sorted(time_per_person.keys(), key=lambda x: get_display_name(x).lower()):
                    display_name = get_display_name(person, include_aliases=True)
                    person_events = events_per_person[person]
                    # Count events per calendar
                    calendar_counts = defaultdict(int)
                    for evt in person_events:
                        calendar_counts[evt['calendar']] += 1
                    calendar_breakdown = ", ".join([f"{cal}: {count}" for cal, count in sorted(calendar_counts.items())])
                    last_seen_dt, days_ago, hours_ago = last_seen_by_person[person]
                    next_dt, days_until, hours_until = next_by_person[person]
                    when_parts = []
                    if last_seen_dt is not None:
                        when_parts.append(f"last seen {format_days_ago(days_ago, hours_ago)} ({last_seen_dt.strftime('%Y-%m-%d')})")
                    if next_dt is not None:
                        when_parts.append(f"next {format_days_until(days_until, hours_until)} ({next_dt.strftime('%Y-%m-%d')})")
                    when_str = f" · {' · '.join(when_parts)}" if when_parts else ""
                    with st.expander(f"{display_name.title()} - {len(person_events)} events ({calendar_breakdown}){when_str}"):
                        for evt in sorted(person_events, key=lambda x: x['date'], reverse=True):
                            if abs(evt['full_duration'] - evt['duration']) > 0.01:
                                hours_str = f"{evt['duration']:.1f}h in range of {evt['full_duration']:.1f}h"
                            else:
                                hours_str = f"{evt['duration']:.1f}h"
                            st.write(f"• **{evt['title']}** - {format_event_when(evt)} ({hours_str}) - *{evt['calendar']}*")
        
        st.divider()
        
        # Discover, Quick Add, and Sample Events section
        st.subheader("🔍 Discover People")
        st.caption("Words appearing frequently in your events")
        
        min_occurrences = st.slider("Minimum occurrences", 2, 10, 2)
        
        potential_names = find_potential_names(df_filtered, exclude_patterns, min_occurrences)
        
        if potential_names:
            # Build list of all known names including aliases
            all_known_names_lower = []
            for person_entry in known_people:
                _, all_names = parse_person_entry(person_entry)
                all_known_names_lower.extend([n.lower() for n in all_names])
            
            hidden_lower = [h.lower() for h in hide_from_discover]
            
            # Option to ignore partial names that are part of known full names
            hide_partial_names = st.checkbox(
                "Hide partial names", 
                value=True,
                help="Hide words that are part of a known person's name (e.g., hide 'John' if 'John Doe' is tracked)"
            )
            
            def is_partial_of_known(word):
                """Check if word is a part of any known person's full name."""
                word_lower = word.lower()
                for known in all_known_names_lower:
                    # Check if word is a part of a multi-word name (but not the full name itself)
                    if ' ' in known and word_lower in known.split() and word_lower != known:
                        return True
                return False
            
            new_potentials = {k: v for k, v in potential_names.items() 
                            if k.lower() not in all_known_names_lower 
                            and k.lower() not in hidden_lower
                            and not (hide_partial_names and is_partial_of_known(k))}
            
            if new_potentials:
                # Use a form to batch add people without reloading
                st.caption("Click to add people to track, or hide from this list:")
                
                # Create checkboxes for each potential name
                selected_to_add = []
                selected_to_hide = []
                for word, data in list(new_potentials.items())[:15]:
                    col_check, col_info, col_hide = st.columns([1, 3, 1])
                    with col_check:
                        if st.checkbox(word, key=f"check_{word}"):
                            selected_to_add.append(word)
                    with col_info:
                        st.caption(f"{data['count']} times · e.g. {data['examples'][0][:30]}...")
                    with col_hide:
                        if st.checkbox("🙈", key=f"hide_{word}", help=f"Hide '{word}' from discover"):
                            selected_to_hide.append(word)
                
                col_add, col_hide_btn = st.columns(2)
                with col_add:
                    if selected_to_add:
                        if st.button(f"➕ Add {len(selected_to_add)} selected", type="primary"):
                            for word in selected_to_add:
                                if word not in st.session_state.settings["known_people"]:
                                    st.session_state.settings["known_people"].append(word)
                            save_settings(st.session_state.settings)
                            st.success(f"Added: {', '.join(selected_to_add)}")
                            st.rerun()
                with col_hide_btn:
                    if selected_to_hide:
                        if st.button(f"🙈 Hide {len(selected_to_hide)} selected"):
                            for word in selected_to_hide:
                                if word not in st.session_state.settings["hide_from_discover"]:
                                    st.session_state.settings["hide_from_discover"].append(word)
                            save_settings(st.session_state.settings)
                            st.success(f"Hidden: {', '.join(selected_to_hide)}")
                            st.rerun()
            else:
                st.success("All frequent words are already in your known people list!")
        else:
            st.info("No frequently occurring words found")
        
        # Quick add input
        st.divider()
        st.subheader("✏️ Quick Add")
        new_person = st.text_input("Add a person manually", placeholder="Enter name...")
        if new_person and st.button("Add", key="quick_add_btn"):
            new_person = new_person.strip()
            if new_person and new_person.lower() not in [p.lower() for p in st.session_state.settings["known_people"]]:
                st.session_state.settings["known_people"].append(new_person)
                save_settings(st.session_state.settings)
                st.success(f"Added: {new_person}")
                st.rerun()
            elif new_person:
                st.warning(f"'{new_person}' is already in your list")
        
        # Sample events section - filter out events with known people
        st.divider()
        st.subheader("📅 Sample Events")
        
        # Filter out events that contain known people
        known_patterns = [re.compile(build_name_pattern(p.lower().strip()))
                          for p in known_people if p.lower().strip()]

        def contains_known_person(title):
            title_lower = title.lower()
            return any(pattern.search(title_lower) for pattern in known_patterns)
        
        attributed = df_filtered['title'].apply(contains_known_person)
        if match_calendar_names:
            # Events already attributed through their calendar name are not
            # unidentified either, so keep them out of the samples.
            named_after = {}

            def calendar_named_after_person(c):
                if c not in named_after:
                    named_after[c] = bool(people_matching_calendar(c, known_people))
                return named_after[c]

            attributed = attributed | df_filtered['calendar'].apply(calendar_named_after_person)
        sample_df = df_filtered[~attributed]
        # Show unique titles only
        sample_events = sample_df.drop_duplicates(subset=['title'])[['title', 'start', 'duration_hours']].head(20)
        sample_events['start'] = sample_events['start'].dt.strftime('%Y-%m-%d')
        sample_events.columns = ['Title', 'Date', 'Hours']
        st.dataframe(sample_events, width="stretch", hide_index=True)

else:
    st.info("👆 Select calendars above to start analyzing")
