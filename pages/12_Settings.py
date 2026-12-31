import glob
import json
import os
import re
from datetime import datetime, time, timedelta

import pandas as pd
import requests
import streamlit as st
import tzlocal

from analysis import DAY_GROUPS, SLEEP_ESTIMATES, WEEKDAY_ABBR, is_all_day, merge_tag_variants, tag_occurrences
from calendar_store import decode_ics_response, get_cache_file_path, hash_url
from utils import (
    calendar_status_of, clear_event_caches, inactive_calendar_names,
    CALENDARS_JSON, CALENDAR_STATUSES, SYNCED_STATUSES, DEFAULT_APP_SETTINGS, LONG_EVENT_MODES, ensure_ics_content, fetch_and_parse_ics, load_all_events_from_cache, load_app_settings, run_parallel,
    load_calendar_urls, load_tag_groups, normalize_calendar_name, normalize_time, read_calendars_config,
    save_app_settings, slot_blocker, write_calendars_config, write_file_with_backup, sort_key_col, sortable_table,
)

st.set_page_config(page_title="Settings", layout="wide")
st.title("⚙️ Settings")
st.caption("Manage your calendars, how time is counted and displayed, the Tags page, free-slot suggestions, "
           "the local event cache, and edit the config files directly.")

# Messages that should survive the rerun after a save. They go into a
# container that always exists: a message added above the tabs would shift
# them, and Streamlit then re-creates them on the first tab.
with st.container():
    for msg in st.session_state.pop("settings_flash", []):
        st.success(msg)


def flash(msg):
    st.session_state.setdefault("settings_flash", []).append(msg)


COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
EDITED_KEYS = ("url", "custom_name", "type", "status", "category", "color")
CALENDAR_TYPES = ("time", "tags")


def is_sharing_link(url):
    """Google Calendar sharing links serve a web page, not the .ics feed."""
    return "calendar.google.com/calendar/u/" in url or "?cid=" in url


def format_age(ts):
    seconds = (datetime.now() - ts).total_seconds()
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{seconds / 3600:.0f} h ago"
    return f"{seconds / 86400:.0f} days ago"


def looks_like_tags(path, threshold=0.9, min_events=5):
    """True if almost all cached events are zero-length or all-day, as in a
    tag calendar (e.g. Oura tags) rather than a calendar of time blocks."""
    try:
        df = pd.read_csv(path, usecols=["start", "end"])
    except Exception:
        return False
    start = pd.to_datetime(df["start"], errors="coerce", utc=True)
    end = pd.to_datetime(df["end"], errors="coerce", utc=True)
    valid = start.notna() & end.notna()
    if valid.sum() < min_events:
        return False
    start, end = start[valid], end[valid]
    marker = (start == end) | is_all_day(start, end)
    return marker.mean() >= threshold


def cache_info(path):
    """Events, first/last start and last update of one cache CSV, with sort
    values for the date columns (see sortable_table)."""
    info = {"Events": 0, "First event": "—", sort_key_col("First event"): None,
            "Last event": "—", sort_key_col("Last event"): None,
            "Updated": "never", sort_key_col("Updated"): None, "Size (KB)": 0.0}
    if not os.path.exists(path):
        return info
    mtime = datetime.fromtimestamp(os.path.getmtime(path))
    info["Updated"] = f"{mtime:%Y-%m-%d %H:%M} ({format_age(mtime)})"
    info[sort_key_col("Updated")] = mtime
    info["Size (KB)"] = round(os.path.getsize(path) / 1024, 1)
    try:
        df = pd.read_csv(path, usecols=["start"])
    except Exception:
        return info
    starts = pd.to_datetime(df["start"], errors="coerce", utc=True).dropna()
    info["Events"] = len(df)
    if not starts.empty:
        info["First event"] = f"{starts.min():%Y-%m-%d}"
        info[sort_key_col("First event")] = starts.min()
        info["Last event"] = f"{starts.max():%Y-%m-%d}"
        info[sort_key_col("Last event")] = starts.max()
    return info


tab_calendars, tab_display, tab_tags, tab_slots, tab_cache, tab_raw = st.tabs(
    ["📅 Calendars", "📊 Data & display", "🏷️ Tags", "💡 Free slots", "💾 Cache & sync", "📝 Raw files"]
)

# =====================================================================
# Calendars
# =====================================================================
def inactive_source_warnings(settings):
    """Notes for hidden or deactivated calendars the sleep settings rely on."""
    mode = settings["slots_sleep_mode"]
    used = []
    if mode in ("calendar", "calendar_plan"):
        used.append(("sleep calendar", settings["slots_sleep_calendar"]))
    if mode == "calendar_plan":
        used.append(("bedtime plan calendar", settings["slots_plan_calendar"]))
    if mode == "markers":
        used.append(("calendar with your sleep events", settings["slots_marker_calendar"]))
    inactive = inactive_calendar_names()
    return [f"'{name}' is your {role} (💡 Free slots tab) but isn't active, so its events aren't used there."
            for role, name in used if name and name in inactive]


def render_calendars_tab():
    has_json = os.path.exists(CALENDARS_JSON)
    if not has_json and os.path.exists("calendars.txt"):
        st.info(
            "Your calendars are configured in `calendars.txt`. Editing here needs `calendars.json`, "
            "which also supports categories and colors. Converting keeps `calendars.txt` untouched; "
            "`calendars.json` is used from then on."
        )
        if st.button("Convert calendars.txt to calendars.json"):
            txt_calendars, _ = load_calendar_urls(calendars_json_file="__none__.json")
            write_calendars_config({"calendars": [
                {"url": c["url"], **({"custom_name": c["custom_name"]} if c["custom_name"] != "Unnamed" else {})}
                for c in (txt_calendars or [])
            ]})
            clear_event_caches()
            flash(f"Converted {len(txt_calendars or [])} calendar(s) to calendars.json.")
            st.rerun()
        return

    try:
        config = read_calendars_config()
    except Exception as e:
        st.error(f"Could not read {CALENDARS_JSON}: {e}. Fix the file by hand, then reload.")
        return

    st.markdown(
        "One row per calendar. **URL** must be the iCal feed itself (in Google Calendar: "
        "*Secret address in iCal format*), or `file:///path/to/calendar.ics`. "
        "Leave **Category** empty to use the name, and **Color** empty for an automatic color. "
        "Set **Type** to `tags` for calendars of markers rather than time blocks, such as "
        "[Oura tags](https://github.com/ramhee98/oura-tags-ical) (☕ Coffee, 🍺 Beer): they're counted "
        "on the Tags page and left out of all hour totals. "
        "Set **Status** to `hidden` to leave a calendar out of every page while it keeps syncing, or to "
        "`deactivated` to stop syncing it too. Its settings and cached events are kept either way."
    )
    editor_df = pd.DataFrame(
        [{k: str(c.get(k, "") or "") for k in EDITED_KEYS} for c in config["calendars"]],
        columns=list(EDITED_KEYS),
    ).astype("object")
    editor_df["type"] = ["tags" if str(t).lower() == "tags" else "time" for t in editor_df["type"]]
    editor_df["status"] = [calendar_status_of(c) for c in config["calendars"]]
    edited = st.data_editor(
        editor_df,
        num_rows="dynamic",
        hide_index=True,
        width="stretch",
        key="calendars_editor",
        column_config={
            "url": st.column_config.TextColumn("URL", width="large", required=True),
            "custom_name": st.column_config.TextColumn("Name"),
            "type": st.column_config.SelectboxColumn(
                "Type", options=list(CALENDAR_TYPES), default="time", required=True,
                help="time = events with durations, tags = markers counted on the Tags page "
                     "(category and color are ignored)",
            ),
            "status": st.column_config.SelectboxColumn(
                "Status", options=list(CALENDAR_STATUSES), default="active", required=True,
                help="active = synced and shown, hidden = synced but not shown on any page, "
                     "deactivated = neither synced nor shown",
            ),
            "category": st.column_config.TextColumn("Category"),
            "color": st.column_config.TextColumn("Color", help="Hex color like #33FF57", validate=r"^(#[0-9a-fA-F]{6})?$"),
        },
    )

    # Color preview of the saved configuration (including automatic colors)
    configured, _ = load_calendar_urls()
    if configured:
        swatches = " ".join(
            f"<span style='white-space:nowrap;margin-right:12px'>"
            f"<span style='display:inline-block;width:12px;height:12px;border-radius:2px;"
            f"background:{c['color']};vertical-align:middle'></span> {c['custom_name']}</span>"
            for c in configured
            if c.get("type") != "tags"
        )
        st.markdown(swatches, unsafe_allow_html=True)

    if st.button("💾 Save calendars", type="primary"):
        originals = {c.get("url"): c for c in config["calendars"]}
        new_calendars, problems, warnings = [], [], []
        seen_urls, seen_names = set(), {}
        for i, row in edited.reset_index(drop=True).iterrows():
            values = {k: ("" if pd.isna(row[k]) else str(row[k]).strip()) for k in EDITED_KEYS}
            if not any(v for k, v in values.items() if k not in ("type", "status")):
                continue  # empty row
            url, name, color = values["url"], values["custom_name"], values["color"]
            label = f"Row {i + 1}" + (f" ({name})" if name else "")
            if not url:
                problems.append(f"{label}: URL is missing.")
                continue
            if not url.startswith(("https://", "http://", "file://")):
                problems.append(f"{label}: URL must start with https://, http:// or file://.")
            elif is_sharing_link(url):
                problems.append(f"{label}: this is a Google Calendar sharing link, not the iCal feed. "
                                "Use the \"Secret address in iCal format\".")
            if url in seen_urls:
                problems.append(f"{label}: this URL is already used by another row.")
            seen_urls.add(url)
            if color and not COLOR_RE.match(color):
                problems.append(f"{label}: color must look like #33FF57.")
            if name:
                if name in seen_names:
                    warnings.append(f"'{name}' is used by rows {seen_names[name]} and {i + 1}; "
                                    "their events are shown together.")
                seen_names.setdefault(name, i + 1)

            # Keep keys this editor doesn't know about (e.g. added by hand)
            entry = {k: v for k, v in originals.get(url, {}).items() if k not in EDITED_KEYS}
            entry = {"url": url, **{k: values[k] for k in ("custom_name", "category", "color") if values[k]}, **entry}
            if values["type"] == "tags":
                entry["type"] = "tags"  # omitted for normal time calendars
            if values["status"] in CALENDAR_STATUSES[1:]:
                entry["status"] = values["status"]  # omitted for active calendars
            new_calendars.append(entry)

        if problems:
            for p in problems:
                st.error(p)
        else:
            new_config = dict(config)
            new_config["calendars"] = new_calendars
            write_calendars_config(new_config)
            clear_event_caches()
            added = len(seen_urls - set(originals))
            removed = len(set(originals) - seen_urls)
            reactivated = sum(1 for c in new_calendars if calendar_status_of(c) != "deactivated"
                              and calendar_status_of(originals.get(c["url"], {})) == "deactivated")
            st.session_state.pop("loaded_events", None)  # Social Analysis reloads its calendars
            flash(
                f"Saved {len(new_calendars)} calendar(s) to {CALENDARS_JSON} "
                f"(previous version kept as {CALENDARS_JSON}.bak)."
                + (f" {added} new: sync them on the Cache & sync tab." if added else "")
                + (f" {reactivated} no longer deactivated: sync to fetch what changed meanwhile." if reactivated else "")
                + (f" {removed} removed: their cached events stay until you clean up unused cache files." if removed else "")
            )
            warnings += inactive_source_warnings(load_app_settings())
            for w in warnings:
                flash("Note: " + w)
            st.rerun()

    with st.expander("🔌 Test a calendar URL"):
        test_url = st.text_input("URL to test", placeholder="https://calendar.google.com/calendar/ical/.../basic.ics")
        if st.button("Test URL") and test_url:
            try:
                if test_url.startswith("file://"):
                    with open(test_url[len("file://"):], "r", encoding="utf-8") as f:
                        content = f.read()
                else:
                    response = requests.get(test_url, timeout=15)
                    response.raise_for_status()
                    content = decode_ics_response(response)
                ensure_ics_content(content)
                name = next((line.split(":", 1)[1].strip() for line in content.splitlines()
                             if line.startswith("X-WR-CALNAME:")), None)
                st.success(f"Valid iCal feed with {content.count('BEGIN:VEVENT')} event(s)"
                           + (f", calendar name: {name}" if name else "") + ".")
            except Exception as e:
                st.error(f"Not usable: {e}")


with tab_calendars:
    render_calendars_tab()

# =====================================================================
# Data & display
# =====================================================================
def time_calendar_names():
    """Names of the time calendars in the local cache (go_to_bed ones too)."""
    events, _ = load_all_events_from_cache("time", keep_plans=True)
    events = events or []  # None before the first sync
    return sorted({normalize_calendar_name(e["calendar_name"]) for e in events if e.get("calendar_name")}, key=str.casefold)


with tab_display:
    settings = load_app_settings()
    with st.form("display_settings"):
        st.markdown("**Counting**")
        long_options = list(LONG_EVENT_MODES)
        long_events = st.radio(
            "All-day & multi-day events",
            long_options,
            index=long_options.index(settings["long_events"]) if settings["long_events"] in long_options else 0,
            format_func=LONG_EVENT_MODES.get,
            horizontal=True,
            help="A 3-day trip counts as 72 hours when counted fully, 56 when "
                 "counting waking hours only (only the nights between its days are taken out). Also available as ⚖️ Data accuracy "
                 "in the sidebar of each page.",
        )
        long_hours = st.number_input(
            "Treat events longer than (hours) as long", min_value=1, max_value=168,
            value=int(settings["long_event_hours"]), step=1,
            help="Events of the sleep calendar (💡 Free slots tab) never count as long.",
        )
        night_hours = st.number_input(
            "Waking hours only: hours of night per night", min_value=0.0, max_value=16.0,
            value=float(settings.get("long_event_night_hours", 8)), step=0.5,
            help="Taken out of a long event for every night it spans, e.g. a "
                 "3-day all-day event counts 56h with 8. Daytime events and single "
                 "all-day events lose nothing.",
        )
        use_sleep = st.checkbox(
            "Waking hours only: use my recorded sleep where available",
            value=bool(settings.get("long_event_use_sleep", True)),
            help="Takes out the sleep your sleep source (💡 Free slots tab) recorded "
                 "during the event instead of the fixed night, e.g. 6.5h on a short "
                 "night. Nights without recorded sleep still use the fixed hours.",
        )
        sleep_source = settings.get("slots_sleep_mode", "none")
        if sleep_source in ("calendar", "calendar_plan"):
            st.caption(f"Recorded sleep comes from the **{settings.get('slots_sleep_calendar') or '?'}** "
                       "calendar (💡 Free slots tab).")
        elif sleep_source == "markers":
            st.caption("Recorded sleep comes from your bedtime and wake-up markers (💡 Free slots tab).")
        else:
            st.caption("No sleep source is set in the 💡 Free slots tab, so every night uses the fixed hours.")
        ignore_free = st.checkbox(
            "Ignore events marked as free",
            value=bool(settings.get("ignore_free_events")),
            help="Leave out events whose availability is \"Free\" instead of \"Busy\" "
                 "(iCal TRANSP:TRANSPARENT). Sync once after updating so the cache "
                 "knows which events are free.",
        )

        st.markdown("**Defaults when a page opens**")
        has_categories = load_calendar_urls()[1] == "json"
        default_view = st.radio(
            "View data by",
            ["calendar", "category"],
            index=1 if settings.get("default_view") == "category" else 0,
            format_func=str.title,
            horizontal=True,
            disabled=not has_categories,
            help=None if has_categories else "Categories need calendars.json.",
        )
        range_options = [1, 3, 6, 12, 24, 0]
        current_range = int(settings.get("default_range_months", 12) or 0)
        default_range = st.selectbox(
            "Date range",
            range_options,
            index=range_options.index(current_range) if current_range in range_options else 3,
            format_func=lambda m: "All data" if m == 0 else f"Last {m} month{'s' if m != 1 else ''}",
        )

        st.markdown("**🎯 Goals**")
        history_weeks = st.slider(
            "History to evaluate on the Goals page (weeks)", 4, 104,
            int(settings.get("goals_history_weeks", 12) or 12),
            help="Default of the slider on the Goals page: the same span for every goal (12 weeks = 84 days, "
                 "12 weeks or 3 months).",
        )
        goal_banner = st.checkbox(
            "Remind me of goals that are behind at the top of every page",
            value=bool(settings.get("goal_banner", True)),
            help="Goals with a Min that fall short even with booked events, once 10 hours of a day, 4 days of a "
                 "week or 10 days of a month are left. Not shown on Home and Goals, which show every goal.",
        )
        st.caption("Sleep and Oura activity are recorded after the fact, so their goals add an estimate "
                   "of what isn't recorded yet (Home, Goals, Weekly Review).")
        sleep_modes = list(SLEEP_ESTIMATES)
        sleep_mode = st.radio(
            "Sleep goals: estimate nights not recorded yet from",
            sleep_modes,
            index=sleep_modes.index(settings.get("goals_sleep_estimate", "usual"))
            if settings.get("goals_sleep_estimate") in sleep_modes else 0,
            format_func=SLEEP_ESTIMATES.get,
            help="Usual sleep = median bedtime and wake-up time of that night of the week over the last 4 weeks. "
                 "The bedtime plan comes from a go_to_bed calendar (🛏️ Go to bed / ⏰ Wake up events); nights "
                 "it doesn't cover use your usual sleep.",
        )
        sleep_measure = st.radio(
            "Sleep goals count",
            ["in_bed", "asleep"],
            index=1 if settings.get("goals_sleep_measure") == "asleep" else 0,
            format_func={"in_bed": "Time in bed", "asleep": "Actual sleep"}.get,
            horizontal=True,
            help="Time in bed = the length of the sleep events. Actual sleep = the sleep time in their titles "
                 "(\"Sleep: 7:17\" from oura-sleep-ical); future nights use your usual share of time in bed asleep.",
        )
        plan_options = [""] + time_calendar_names()
        current_plan = settings.get("goals_sleep_plan_calendar") or ""
        plan_calendar = st.selectbox(
            "Bedtime plan calendar",
            plan_options if current_plan in plan_options else plan_options + [current_plan],
            index=(plan_options if current_plan in plan_options else plan_options + [current_plan]).index(current_plan),
            format_func=lambda c: c or "Automatic (go_to_bed calendars)",
            help="Automatic finds go_to_bed calendars by their event IDs (go-to-bed-…).",
        )
        activity_mode = st.radio(
            "Oura activity goals",
            ["average", "off"],
            index=1 if settings.get("goals_activity_estimate") == "off" else 0,
            format_func={"average": "Add my average per weekday (last 4 weeks)", "off": "Don't estimate"}.get,
            horizontal=True,
        )

        if st.form_submit_button("💾 Save", type="primary"):
            settings.update({
                "goals_history_weeks": int(history_weeks),
                "goal_banner": bool(goal_banner),
                "goals_sleep_estimate": sleep_mode,
                "goals_sleep_plan_calendar": plan_calendar,
                "goals_sleep_measure": sleep_measure,
                "goals_activity_estimate": activity_mode,
                "long_events": long_events,
                "long_event_hours": int(long_hours),
                "long_event_night_hours": float(night_hours),
                "long_event_use_sleep": bool(use_sleep),
                "ignore_free_events": bool(ignore_free),
                "default_view": default_view,
                "default_range_months": int(default_range),
            })
            save_app_settings(settings)
            flash("Saved. Pages use the new defaults the next time they open.")
            st.rerun()

# =====================================================================
# Tags page
# =====================================================================
RANGE_OPTIONS = [1, 3, 6, 12, 24, 0]


def range_label(months):
    return "All data" if months == 0 else f"Last {months} month{'s' if months != 1 else ''}"


def known_tags(merge):
    """Tag names in the cached tag calendars (without monthly summaries)."""
    events, _ = load_all_events_from_cache("tags")
    if not events:
        return []
    df = pd.DataFrame(events)
    df["calendar"] = df["calendar_name"].apply(normalize_calendar_name)
    occ = tag_occurrences(normalize_time(df, tz="local"))
    if merge:
        occ = merge_tag_variants(occ)
    return sorted(occ["tag"].unique(), key=str.casefold)


def render_tags_tab():
    calendars, _ = load_calendar_urls(statuses=CALENDAR_STATUSES)
    tag_calendar_names = sorted({normalize_calendar_name(c["custom_name"])
                                 for c in (calendars or []) if c.get("type") == "tags"})
    if not tag_calendar_names:
        st.info("No tag calendars configured. Set a calendar's Type to `tags` on the Calendars tab first.")
        return

    settings = load_app_settings()
    tags = known_tags(settings["tags_merge_variants"])
    group_names = [g["name"] for g in load_tag_groups()]
    if not tags:
        st.caption("No tag events cached yet: sync the tag calendars to pick hidden or fixed tags here.")

    def keep_known(values, options):
        return [v for v in values if v in options]

    with st.form("tag_settings"):
        st.markdown("**Charts**")
        chart_mode = st.radio(
            "Preselected in the charts",
            ["top", "fixed"],
            index=1 if settings["tags_chart_mode"] == "fixed" else 0,
            format_func={"top": "The most frequent", "fixed": "A fixed list"}.get,
            horizontal=True,
        )
        top_n = st.number_input("How many of the most frequent", min_value=1, max_value=20,
                                value=int(settings["tags_chart_top_n"]), step=1)
        fixed_options = group_names + [t for t in tags if t not in group_names]
        if any(c["type"] == "tags" and c["status"] != "active" for c in calendars):
            # Keep saved tags that may come from a hidden calendar.
            fixed_options += [t for t in settings["tags_chart_fixed"] if t not in fixed_options]
        fixed = st.multiselect(
            "Fixed list (groups and tags, in this order)",
            fixed_options,
            default=keep_known(settings["tags_chart_fixed"], fixed_options),
            help="Groups only appear in the group views and single tags only where they aren't grouped, "
                 "so pick both if you switch views.",
        )
        fill = st.checkbox(
            "Replace fixed entries without data in the date range by the most frequent ones",
            value=bool(settings["tags_chart_fill"]),
        )
        keep = st.checkbox(
            "Keep my chart selection when I switch the view or date range",
            value=bool(settings["tags_keep_selection"]),
            help="Otherwise the selection resets to the preselection above whenever the list of tags changes. "
                 "Kept until the browser tab is reloaded.",
        )

        st.markdown("**Summary table**")
        average_labels = {"day": "per day", "week": "per week", "month": "per month"}
        averages = st.multiselect(
            "Averages", list(average_labels),
            default=[a for a in settings.get("tags_summary_averages", list(average_labels)) if a in average_labels],
            format_func=average_labels.get,
            help="Total divided by the days, weeks or months (of 30.4 days) in the date range.",
        )

        st.markdown("**Defaults when the page opens**")
        view_labels = {"grouped": "Groups + ungrouped tags", "groups": "Groups only", "tags": "Single tags"}
        views = list(view_labels)
        default_view = st.radio("Show", views, format_func=view_labels.get, horizontal=True,
                                index=views.index(settings["tags_default_view"])
                                if settings["tags_default_view"] in views else 0,
                                help="Only used once tag groups exist.")
        granularities = ["Day", "Week", "Month"]
        granularity = st.radio("Count per", granularities, horizontal=True,
                               index=granularities.index(settings["tags_default_granularity"])
                               if settings["tags_default_granularity"] in granularities else 1)
        range_choices = [None] + RANGE_OPTIONS
        current = settings["tags_range_months"]
        tags_range = st.selectbox(
            "Date range",
            range_choices,
            index=range_choices.index(current) if current in range_choices else 0,
            format_func=lambda m: (f"Same as the other pages ({range_label(int(settings['default_range_months'] or 0))})"
                                   if m is None else range_label(m)),
        )
        if len(tag_calendar_names) > 1:
            default_calendars = st.multiselect(
                "Tag calendars", tag_calendar_names,
                default=keep_known(settings["tags_default_calendars"], tag_calendar_names),
                help="Leave empty to select all.",
            )
        else:
            default_calendars = settings["tags_default_calendars"]

        st.markdown("**Tag names**")
        hidden_options = sorted(set(tags) | set(settings["tags_hidden"]), key=str.casefold)
        hidden = st.multiselect(
            "Hidden tags", hidden_options, default=settings["tags_hidden"],
            help="Left out of the Tags page entirely, including groups and keywords.",
        )
        merge = st.checkbox(
            "Merge tags that differ only in the emoji variant or spacing (☕ Coffee and ☕️ Coffee)",
            value=bool(settings["tags_merge_variants"]),
        )

        if st.form_submit_button("💾 Save", type="primary"):
            if chart_mode == "fixed" and not fixed:
                st.error("Pick at least one group or tag for the fixed list, or use the most frequent.")
            else:
                settings.update({
                    "tags_chart_mode": chart_mode,
                    "tags_chart_top_n": int(top_n),
                    "tags_chart_fixed": fixed,
                    "tags_chart_fill": fill,
                    "tags_keep_selection": keep,
                    "tags_default_view": default_view,
                    "tags_default_granularity": granularity,
                    "tags_range_months": tags_range,
                    "tags_default_calendars": default_calendars,
                    "tags_hidden": hidden,
                    "tags_merge_variants": merge,
                    "tags_summary_averages": [a for a in average_labels if a in averages],
                })
                save_app_settings(settings)
                # Let the Tags page start from the new preselection
                st.session_state.pop("tags_chart_selection", None)
                flash("Saved the Tags settings.")
                st.rerun()


with tab_tags:
    render_tags_tab()

# =====================================================================
# Free slots
# =====================================================================
SCHEDULE_DAYS = list(DAY_GROUPS) + WEEKDAY_ABBR


def to_time(text, default="00:00"):
    try:
        h, m = str(text or default).split(":")[:2]
        return time(int(h), int(m))
    except ValueError:
        return time(0, 0)


def hm(t):
    return t.strftime("%H:%M") if isinstance(t, time) else str(t)[:5]


TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
SLOT_KEYS = [k for k in DEFAULT_APP_SETTINGS if k.startswith("slots_")]


def slot_settings_problems(data):
    """Problems with the free-slot keys ("slots_...") of `data`, [] if fine."""
    problems = []
    for key in data:
        if key.startswith("slots_") and key not in DEFAULT_APP_SETTINGS:
            problems.append(f'Unknown key "{key}". Known keys: {", ".join(SLOT_KEYS)}.')

    def check(key, ok, expected):
        if key in data and not ok(data[key]):
            problems.append(f'"{key}" must be {expected}, not {json.dumps(data[key], ensure_ascii=False)}.')

    is_time = lambda v: isinstance(v, str) and bool(TIME_RE.match(v))
    is_int = lambda lo, hi: (lambda v: isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi)
    for key in ("slots_free_blocks", "slots_new_calendars_block", "slots_all_day_blocks", "slots_sleep_fallback"):
        check(key, lambda v: isinstance(v, bool), "true or false")
    for key in ("slots_sleep_calendar", "slots_marker_calendar", "slots_plan_calendar", "slots_bed_text",
                "slots_wake_text"):
        check(key, lambda v: isinstance(v, str), "a text")
    check("slots_blocking_mode", lambda v: v in ("all", "custom"), '"all" or "custom"')
    check("slots_sleep_mode", lambda v: v in ("none", "calendar", "calendar_plan", "markers"),
          '"none", "calendar", "calendar_plan" or "markers"')
    check("slots_wake_mode", lambda v: v in ("event", "fixed"), '"event" or "fixed"')
    check("slots_winddown_minutes", is_int(0, 240), "a whole number from 0 to 240")
    check("slots_min_minutes", is_int(5, 480), "a whole number from 5 to 480")
    check("slots_buffer_minutes", is_int(0, 240), "a whole number from 0 to 240")
    check("slots_max_per_goal", is_int(1, 20), "a whole number from 1 to 20")
    check("slots_calendars", lambda v: isinstance(v, dict) and all(
        isinstance(c, dict) and set(c) <= {"block", "free"} and all(isinstance(x, bool) for x in c.values())
        for c in v.values()), '{"Calendar name": {"block": true, "free": false}, ...}')
    check("slots_wake_times", lambda v: isinstance(v, dict) and all(
        d in WEEKDAY_ABBR and is_time(t) for d, t in v.items()), '{"Mon": "07:00", ...} with times as HH:MM')
    if "slots_schedule" in data:
        rows = data["slots_schedule"]
        if not isinstance(rows, list):
            problems.append('"slots_schedule" must be a list of {"day", "from", "to", "label"}.')
        else:
            for i, row in enumerate(rows, start=1):
                if not isinstance(row, dict):
                    problems.append(f"slots_schedule row {i} must be an object.")
                    continue
                if row.get("day") not in SCHEDULE_DAYS:
                    problems.append(f'slots_schedule row {i}: "day" must be one of {", ".join(SCHEDULE_DAYS)}.')
                for key in ("from", "to"):
                    if not is_time(row.get(key)):
                        problems.append(f'slots_schedule row {i}: "{key}" must be a time like "08:00".')
                if row.get("from") == row.get("to") and is_time(row.get("from")):
                    problems.append(f"slots_schedule row {i}: from and to are equal (would block 24 hours).")
                extra = set(row) - {"day", "from", "to", "label"}
                if extra:
                    problems.append(f"slots_schedule row {i}: unknown key(s) {', '.join(sorted(extra))}.")
    return problems


def reset_slot_widgets():
    """Forget the free-slot widgets' values so they show the saved file."""
    for key in [k for k in st.session_state if str(k).startswith("slots_")]:
        del st.session_state[key]


def render_slots_tab():
    settings = load_app_settings()
    # Hidden and deactivated calendars stay listed, so saving keeps their choices.
    calendars, _ = load_calendar_urls(statuses=CALENDAR_STATUSES)
    calendars = calendars or []
    time_calendars = sorted({normalize_calendar_name(c["custom_name"]) for c in calendars if c.get("type") != "tags"})
    all_calendars = sorted({normalize_calendar_name(c["custom_name"]) for c in calendars})
    st.caption(
        "The 💡 Suggested slots on the Goals page look for free time to reach your goals. Here you decide "
        "what counts as not free: events of blocking calendars, fixed times every week, and sleep."
    )

    # --- Blocking calendars ---
    st.markdown("**Blocking calendars**")
    mode = st.radio(
        "Which calendars block time",
        ["all", "custom"],
        index=1 if settings["slots_blocking_mode"] == "custom" else 0,
        format_func={"all": "All calendars (also ones added later)", "custom": "Choose per calendar"}.get,
        horizontal=True,
        key="slots_mode",
    )
    if mode == "all":
        free_blocks = st.checkbox(
            "Events marked as free block too", value=bool(settings["slots_free_blocks"]), key="slots_free_all",
            help="Calendar apps let you show an event as Free or Busy. Off = only busy events block.",
        )
        per_calendar, new_block = settings["slots_calendars"], settings["slots_new_calendars_block"]
    else:
        free_blocks = settings["slots_free_blocks"]
        saved = settings["slots_calendars"]
        rows = [{"Calendar": c,
                 "Blocks": bool(saved.get(c, {}).get("block", True)),
                 "Free events block too": bool(saved.get(c, {}).get("free", False))} for c in time_calendars]
        edited = st.data_editor(
            pd.DataFrame(rows, columns=["Calendar", "Blocks", "Free events block too"]),
            hide_index=True, width="stretch", key="slots_calendar_editor",
            disabled=["Calendar"],
            column_config={
                "Blocks": st.column_config.CheckboxColumn(help="Events of this calendar are never suggested over"),
                "Free events block too": st.column_config.CheckboxColumn(
                    help="Off = only events shown as Busy block; on = events shown as Free block too"),
            },
        )
        per_calendar = {r["Calendar"]: {"block": bool(r["Blocks"]), "free": bool(r["Free events block too"])}
                        for r in edited.to_dict("records")}
        new_block = st.checkbox(
            "Calendars added later block time (busy events only)",
            value=bool(settings["slots_new_calendars_block"]), key="slots_new_block",
        )
    all_day_blocks = st.checkbox(
        "All-day events block the whole day", value=bool(settings["slots_all_day_blocks"]), key="slots_all_day",
        help="E.g. trips or holidays. Off = all-day events never block.",
    )
    st.caption("Tag calendars and hidden or deactivated calendars never block. Events marked as free are only known after a sync.")

    # --- Weekly schedule ---
    st.markdown("**Blocked every week**")
    st.caption(
        "Times that are never suggested, e.g. Mon 08:00–10:00 and 13:00–15:00. Pick a weekday, Weekdays, "
        "Weekend or Every day; a block that ends before it starts runs past midnight (22:00–07:00)."
    )
    schedule_df = pd.DataFrame(
        [{"day": r.get("day", "Every day"), "from": to_time(r.get("from")), "to": to_time(r.get("to")),
          "label": r.get("label", "")} for r in settings["slots_schedule"]],
        columns=["day", "from", "to", "label"],
    )
    edited_schedule = st.data_editor(
        schedule_df, num_rows="dynamic", hide_index=True, width="stretch", key="slots_schedule_editor",
        column_config={
            "day": st.column_config.SelectboxColumn("Day", options=SCHEDULE_DAYS, required=True, default="Every day"),
            "from": st.column_config.TimeColumn("From", format="HH:mm", step=300, required=True),
            "to": st.column_config.TimeColumn("To", format="HH:mm", step=300, required=True),
            "label": st.column_config.TextColumn("Label"),
        },
    )
    schedule = [
        {"day": r["day"], "from": hm(r["from"]), "to": hm(r["to"]), "label": str(r["label"] or "").strip()}
        for r in edited_schedule.to_dict("records")
        if isinstance(r["day"], str) and r["from"] is not None and r["to"] is not None
        and not pd.isna(r["from"]) and not pd.isna(r["to"])
    ]

    # --- Sleep ---
    st.markdown("**Sleep**")
    sleep_modes = {"none": "Only the weekly blocks above", "calendar": "A sleep calendar",
                   "calendar_plan": "A sleep calendar + bedtime plan",
                   "markers": "\"Going to bed\" / \"waking up\" events"}
    sleep_mode = st.radio("Sleep comes from", list(sleep_modes), format_func=sleep_modes.get, horizontal=True,
                          index=list(sleep_modes).index(settings["slots_sleep_mode"])
                          if settings["slots_sleep_mode"] in sleep_modes else 0, key="slots_sleep_mode")
    sleep_calendar, marker_calendar = settings["slots_sleep_calendar"], settings["slots_marker_calendar"]
    plan_calendar = settings.get("slots_plan_calendar", "")
    bed_text, wake_mode = settings["slots_bed_text"], settings["slots_wake_mode"]
    wake_text, wake_times = settings["slots_wake_text"], dict(settings["slots_wake_times"])
    winddown, fallback = settings["slots_winddown_minutes"], settings["slots_sleep_fallback"]
    if sleep_mode in ("calendar", "calendar_plan"):
        if not all_calendars:
            st.info("No calendars configured.")
        else:
            guess = next((i for i, c in enumerate(all_calendars)
                          if any(w in c.casefold() for w in ("sleep", "schlaf"))), 0)
            sleep_calendar = st.selectbox(
                "Sleep calendar", all_calendars,
                index=all_calendars.index(sleep_calendar) if sleep_calendar in all_calendars else guess,
                key="slots_sleep_calendar", help="Every event in it counts as sleep, from its start to its end.",
            )
        if sleep_mode == "calendar_plan":
            options = [""] + all_calendars
            plan_calendar = st.selectbox(
                "Bedtime plan calendar", options,
                index=options.index(plan_calendar) if plan_calendar in options else 0,
                format_func=lambda c: c or "Automatic (go_to_bed calendars)", key="slots_plan_calendar",
                help="Nights without recorded sleep use the planned bedtime and wake-up time of a go_to_bed "
                     "calendar (🛏️ Go to bed / ⏰ Wake up events); Automatic finds it by its event IDs. "
                     "Neither the sleep calendar nor the plan counts as busy.",
            )
    elif sleep_mode == "markers":
        options = [""] + all_calendars
        marker_calendar = st.selectbox(
            "Look for the events in", options,
            index=options.index(marker_calendar) if marker_calendar in options else 0,
            format_func=lambda c: c or "Any calendar", key="slots_marker_calendar",
        )
        c1, c2 = st.columns(2)
        bed_text = c1.text_input("Going to bed: event name contains", bed_text, key="slots_bed_text",
                                 help="Ignoring case. Sleep starts at this event's start.")
        wake_mode = c2.radio("Sleep ends at", ["event", "fixed"], index=1 if wake_mode == "fixed" else 0,
                             format_func={"event": "A \"waking up\" event", "fixed": "A fixed time per day"}.get,
                             horizontal=True, key="slots_wake_mode")
        if wake_mode == "event":
            wake_text = c2.text_input("Waking up: event name contains", wake_text, key="slots_wake_text",
                                      help="The first such event within 16 hours ends the sleep; "
                                           "without one, sleep lasts 8 hours.")
        else:
            cols = st.columns(7)
            wake_times = {d: hm(cols[i].time_input(d, to_time(wake_times.get(d), "07:00"),
                                                   step=timedelta(minutes=5), key=f"slots_wake_{d}"))
                          for i, d in enumerate(WEEKDAY_ABBR)}
    for warning in inactive_source_warnings({
            "slots_sleep_mode": sleep_mode, "slots_sleep_calendar": sleep_calendar,
            "slots_plan_calendar": plan_calendar, "slots_marker_calendar": marker_calendar}):
        st.warning(warning)
    if sleep_mode != "none":
        c1, c2 = st.columns(2)
        winddown = c1.number_input("Time to do nothing before going to bed (minutes)", 0, 240,
                                   int(winddown), step=5, key="slots_winddown")
        fallback = c2.checkbox("On nights without data, use my usual sleep times (last 4 weeks)",
                               value=bool(fallback), key="slots_fallback",
                               help="Future nights usually have no sleep events yet; this keeps them blocked.")

    # --- Slots ---
    st.markdown("**Suggestions**")
    c1, c2, c3 = st.columns(3)
    min_minutes = c1.number_input("Shortest slot (minutes)", 15, 240, int(settings["slots_min_minutes"]), step=15,
                                  key="slots_min")
    buffer_minutes = c2.number_input("Buffer around events (minutes)", 0, 120, int(settings["slots_buffer_minutes"]),
                                     step=5, key="slots_buffer")
    max_slots = c3.number_input("Suggestions per goal", 1, 10, int(settings["slots_max_per_goal"]), step=1,
                                key="slots_max")

    new_settings = dict(settings)
    new_settings.update({
        "slots_blocking_mode": mode,
        "slots_free_blocks": bool(free_blocks),
        "slots_calendars": per_calendar,
        "slots_new_calendars_block": bool(new_block),
        "slots_all_day_blocks": bool(all_day_blocks),
        "slots_schedule": schedule,
        "slots_sleep_mode": sleep_mode,
        "slots_sleep_calendar": sleep_calendar,
        "slots_marker_calendar": marker_calendar,
        "slots_plan_calendar": plan_calendar,
        "slots_bed_text": str(bed_text).strip(),
        "slots_wake_mode": wake_mode,
        "slots_wake_text": str(wake_text).strip(),
        "slots_wake_times": wake_times,
        "slots_winddown_minutes": int(winddown),
        "slots_sleep_fallback": bool(fallback),
        "slots_min_minutes": int(min_minutes),
        "slots_buffer_minutes": int(buffer_minutes),
        "slots_max_per_goal": int(max_slots),
    })

    # --- Preview with the values above (saved or not) ---
    with st.expander("👀 Preview: blocked and free time in the next 7 days"):
        now = pd.Timestamp.now(tz=tzlocal.get_localzone())
        try:
            blocked_for, nights_for = slot_blocker(new_settings, now)
        except Exception as e:  # e.g. a schedule row being edited
            st.warning(f"Can't preview: {e}")
        else:
            lo = now.normalize()
            preview = []
            for i in range(7):
                a, b = lo + pd.Timedelta(days=i), lo + pd.Timedelta(days=i + 1)
                blocked = blocked_for(a, b)
                free = 24 - sum((y - x).total_seconds() for x, y in blocked) / 3600
                preview.append({"Day": a.strftime("%a %d.%m."), sort_key_col("Day"): a,
                                "Free (h)": round(free, 1),
                                "Blocked": ", ".join(f"{x:%H:%M}–{y:%H:%M}" for x, y in blocked) or "—"})
            st.dataframe(sortable_table(pd.DataFrame(preview)), hide_index=True, width="stretch")
            if sleep_mode != "none":
                nights = nights_for(lo - pd.Timedelta(days=3), lo + pd.Timedelta(days=7))
                if nights:
                    st.dataframe(sortable_table(pd.DataFrame([{
                        "Night of": f"{n:%a %d.%m.}", sort_key_col("Night of"): n,
                        "Bed": f"{bed:%a %H:%M}", sort_key_col("Bed"): bed,
                        "Wake": f"{wake:%a %H:%M}", sort_key_col("Wake"): wake,
                        "From": {"event": "event", "plan": "bedtime plan"}.get(src, "usual times"),
                    } for n, bed, wake, src in nights])), hide_index=True, width="stretch")
                else:
                    st.info("No sleep found: check the calendar or the event names, and sync.")
            st.caption("Blocked times include the buffer around events. Free hours count every gap, also "
                       "ones shorter than the shortest slot.")

    if st.button("💾 Save free-slot settings", type="primary"):
        problems = []
        if sleep_mode == "markers" and not new_settings["slots_bed_text"]:
            problems.append("Enter the text of your going-to-bed events.")
        if sleep_mode == "markers" and wake_mode == "event" and not new_settings["slots_wake_text"]:
            problems.append("Enter the text of your waking-up events, or use a fixed time per day.")
        if sleep_mode in ("calendar", "calendar_plan") and not sleep_calendar:
            problems.append("Pick a sleep calendar.")
        for p in problems:
            st.error(p)
        if not problems:
            save_app_settings(new_settings)
            flash("Saved the free-slot settings.")
            st.rerun()


with tab_slots:
    render_slots_tab()

# =====================================================================
# Cache & sync
# =====================================================================
with tab_cache:
    # Every calendar, so the cache files of hidden and deactivated ones
    # don't end up under "Unused cache files".
    calendars, _ = load_calendar_urls(statuses=CALENDAR_STATUSES)
    calendars = calendars or []
    synced = [c for c in calendars if c["status"] in SYNCED_STATUSES]
    st.caption(
        "Events are cached as CSV files in `data/`. While the app is running, all calendars sync "
        "automatically every 24 hours. Events older than 30 days stay in the cache even after they "
        "disappear from the source calendar."
    )

    def _save_sync_scope():
        settings = load_app_settings()
        settings["sync_scope"] = st.session_state.sync_scope
        save_app_settings(settings)

    scopes = {"all": "All calendars", "page": "Only the calendars the page shows"}
    current_scope = load_app_settings().get("sync_scope", "all")
    st.radio(
        "🔄 Sync Calendars on a page fetches",
        list(scopes),
        index=1 if current_scope == "page" else 0,
        format_func=scopes.get,
        horizontal=True,
        key="sync_scope",
        on_change=_save_sync_scope,
        help="Only the calendars the page shows: time calendars on Search, Compare Periods, Trends and "
             "AI Insights, tag calendars on the Tags page. Faster, but the other calendars stay as cached until "
             "you sync them, sync on Home, or the automatic daily sync runs. Home always syncs all calendars. "
             "Saved immediately.",
    )

    with st.expander("🩺 Calendar health checks"):
        st.caption("Every sync records whether each calendar URL still works; see the Calendar Health page.")
        hs = load_app_settings()
        with st.form("health_settings"):
            h1, h2 = st.columns(2)
            fail_threshold = h1.number_input(
                "Failed fetches in a row before a calendar counts as failing", 1, 10,
                int(hs["health_fail_threshold"]), help="A single failure is only a warning, so a short outage "
                                                       "of the calendar server doesn't turn it red.")
            drop_percent = h2.number_input("Warn when the event count drops by (%)", 10, 100,
                                           int(hs["health_drop_percent"]), step=5)
            frozen_days = h1.number_input(
                "Warn when nothing in a feed changed for (days, 0 = off)", 0, 3650, int(hs["health_frozen_days"]),
                help="Uses the LAST-MODIFIED of the events. A calendar that's no longer updated, e.g. an old "
                     "export, shows up here.")
            slow_seconds = h2.number_input("Warn when a fetch takes longer than (seconds)", 1, 60,
                                           int(hs["health_slow_seconds"]))
            stale_hours = h1.number_input("Warn when a calendar wasn't checked for (hours)", 1, 720,
                                          int(hs["health_stale_hours"]),
                                          help="The automatic sync runs every 24 hours while the app is running.")
            banner = h2.checkbox("Show failing calendars at the top of every page", value=bool(hs["health_banner"]))
            if st.form_submit_button("💾 Save health settings"):
                hs.update({
                    "health_fail_threshold": int(fail_threshold),
                    "health_drop_percent": int(drop_percent),
                    "health_frozen_days": int(frozen_days),
                    "health_slow_seconds": int(slow_seconds),
                    "health_stale_hours": int(stale_hours),
                    "health_banner": bool(banner),
                })
                save_app_settings(hs)
                flash("Saved the health settings.")
                st.rerun()

    rows, tag_hints = [], []
    for c in calendars:
        path = get_cache_file_path(c["url"])
        info = cache_info(path)
        rows.append({"Calendar": c["custom_name"], "Type": c.get("type", "time"), "Status": c["status"],
                     "Category": c["category"] or "—", **info})
        if c.get("type") != "tags" and looks_like_tags(path):
            tag_hints.append(c["custom_name"])
    if rows:
        st.dataframe(sortable_table(pd.DataFrame(rows)), width="stretch", hide_index=True)
        for name in tag_hints:
            st.info(
                f"**{name}** looks like a tag calendar: almost all of its events are all-day or have no "
                "duration, so they add whole days or nothing to your totals. If it holds markers like "
                "☕ Coffee rather than time blocks, set its Type to `tags` on the Calendars tab."
            )
    else:
        st.info("No calendars configured.")

    if calendars:
        names = [f"{c['custom_name']}" for c in calendars]
        c1, c2, c3 = st.columns([2, 1, 1])
        with c1:
            choice = st.selectbox("Calendar", range(len(calendars)), format_func=lambda i: names[i])
        selected = calendars[choice]
        with c2:
            st.write("")
            if st.button("🔄 Sync this calendar", width="stretch", disabled=selected["status"] == "deactivated",
                         help="Deactivated calendars aren't synced." if selected["status"] == "deactivated" else None):
                with st.spinner(f"Syncing {selected['custom_name']}..."):
                    try:
                        events = fetch_and_parse_ics(selected["url"], selected["custom_name"])
                        clear_event_caches()
                        flash(f"Synced {selected['custom_name']}: {len(events)} cached events.")
                        st.rerun()
                    except Exception as e:
                        st.error(f"Sync failed for {selected['custom_name']}: {e}")
        with c3:
            st.write("")
            if st.button("🔄 Sync all calendars", width="stretch", disabled=not synced):
                progress = st.progress(0.0, text=f"Syncing {len(synced)} calendar(s)...")
                results = run_parallel(
                    lambda c: fetch_and_parse_ics(c["url"], c["custom_name"]), synced,
                    on_done=lambda n: progress.progress(n / len(synced), text=f"Synced {n} of {len(synced)}..."),
                )
                failed = [f"{c['custom_name']}: {r}" for c, r in zip(synced, results) if isinstance(r, Exception)]
                progress.empty()
                clear_event_caches()
                for f in failed:
                    st.error(f)
                if not failed:
                    flash(f"Synced {len(synced)} calendar(s).")
                    st.rerun()

        with st.expander(f"🗑️ Clear the cache of {selected['custom_name']}"):
            st.warning(
                "This deletes all cached events of this calendar. The next sync only brings back what "
                "the source calendar still contains, so older events that were removed there are lost."
            )
            confirm = st.checkbox(f"Yes, delete the cached events of {selected['custom_name']}")
            if st.button("Delete cache", disabled=not confirm):
                path = get_cache_file_path(selected["url"])
                if os.path.exists(path):
                    os.remove(path)
                clear_event_caches()
                flash(f"Cleared the cache of {selected['custom_name']}.")
                st.rerun()

    # --- Cache files that no configured calendar uses ---
    used = {f"{hash_url(c['url'])}.csv" for c in calendars}
    orphans = [p for p in sorted(glob.glob("data/*.csv")) if os.path.basename(p) not in used]
    st.subheader("Unused cache files")
    if not orphans:
        st.caption("Every cache file belongs to a configured calendar.")
    else:
        orphan_rows = []
        for p in orphans:
            try:
                first = pd.read_csv(p, usecols=["calendar"], nrows=1)["calendar"]
                former_name = str(first.iloc[0]) if not first.empty else "?"
            except Exception:
                former_name = "?"
            orphan_rows.append({"File": os.path.basename(p), "Former calendar": former_name, **cache_info(p)})
        st.caption(
            f"{len(orphans)} cache file(s) belong to calendars that were removed or whose URL changed. "
            "Re-adding the same URL would reuse its file, including events older than 30 days."
        )
        select_all = st.checkbox("Select all", key="orphans_select_all")
        # The editor can't show text over sort values; the ISO date text sorts fine as it is.
        orphan_df = pd.DataFrame(orphan_rows)
        orphan_df = orphan_df.drop(columns=[c for c in orphan_df.columns if c.startswith(sort_key_col(""))])
        orphan_df.insert(0, "Delete", select_all)
        edited_orphans = st.data_editor(
            orphan_df,
            width="stretch",
            hide_index=True,
            # Re-key on "Select all" so toggling it resets the individual ticks
            key=f"orphans_editor_{select_all}",
            disabled=[c for c in orphan_df.columns if c != "Delete"],
            column_config={"Delete": st.column_config.CheckboxColumn("Delete", help="Tick the files to delete")},
        )
        to_delete = edited_orphans.loc[edited_orphans["Delete"].fillna(False).astype(bool), "File"].tolist()
        if to_delete:
            confirm = st.checkbox(
                f"Yes, delete {len(to_delete)} selected file(s): {', '.join(to_delete)}",
                key="orphans_confirm",
            )
        else:
            confirm = False
            st.caption("Tick the files you want to delete.")
        if st.button(f"Delete selected ({len(to_delete)})", disabled=not confirm):
            for name in to_delete:
                path = os.path.join("data", name)
                if path in orphans and os.path.exists(path):
                    os.remove(path)
            flash(f"Deleted {len(to_delete)} unused cache file(s): {', '.join(to_delete)}.")
            st.rerun()


# =====================================================================
# Raw config files
# =====================================================================
# File -> (what it holds, required top-level list key or None, session
# state keys that hold a copy of it and must be reloaded after a save)
CONFIG_FILES = {
    "calendars.json": ("Calendars: URL, name, type, status, category, color", "calendars", ["loaded_events"]),
    "calendars.txt": ("Calendars, one URL per line (only used without calendars.json)", None, []),
    "app_settings.json": ("Settings from this page", None, ["tags_chart_selection"]),
    "goals.json": ("Goals", "goals", []),
    "tag_groups.json": ("Tag groups", "groups", ["tag_groups_draft", "tag_groups_next_id"]),
    "social_analysis_settings.json": ("Social Analysis settings", None, ["settings"]),
    "ai_config.json": ("AI Insights prompts and model settings", None, []),
}


def validate_config(name, text):
    """Error message for invalid file content, or None."""
    if not name.endswith(".json"):
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        return f"Invalid JSON at line {e.lineno}, column {e.colno}: {e.msg}."
    if not isinstance(data, dict):
        return "The file must contain a JSON object ({ ... })."
    list_key = CONFIG_FILES[name][1]
    if list_key and not isinstance(data.get(list_key, []), list):
        return f'"{list_key}" must be a list ([ ... ]).'
    if name == "calendars.json":
        for i, c in enumerate(data.get("calendars", []), start=1):
            if not isinstance(c, dict) or not str(c.get("url", "")).strip():
                return f"Calendar {i} needs a \"url\"."
            if c.get("status") and str(c["status"]).strip().lower() not in CALENDAR_STATUSES:
                return f"Calendar {i}: \"status\" must be one of {', '.join(CALENDAR_STATUSES)}."
    if name == "tag_groups.json":
        for i, g in enumerate(data.get("groups", []), start=1):
            weights = g.get("weights", {}) if isinstance(g, dict) else {}
            if not isinstance(weights, dict):
                return f'Group {i}: "weights" must be an object like {{"Flat White": 2, "Decaf": 0}}.'
            for key, value in weights.items():
                if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                    return f'Group {i}: the weight of "{key}" must be a number of 0 or more.'
    if name == "app_settings.json":
        problems = slot_settings_problems(data)
        if problems:
            return " ".join(problems)
    return None


def render_raw_tab():
    st.caption(
        "Edit the config files as text. Saving checks that JSON files are valid and keeps the previous "
        "version as `<file>.bak`. Secrets such as the OpenAI key live in `.env` and aren't shown here."
    )
    names = list(CONFIG_FILES)
    name = st.selectbox(
        "File", names,
        format_func=lambda n: f"{n} — {CONFIG_FILES[n][0]}" + ("" if os.path.exists(n) else " (not created yet)"),
        key="raw_file",
    )
    exists = os.path.exists(name)
    original = ""
    if exists:
        with open(name, "r", encoding="utf-8") as f:
            original = f.read()
    # Bumping the version gives the text area a new key, i.e. reloads it from disk
    version = st.session_state.setdefault("raw_version", 0)
    text_key = f"raw_text_{name}_{version}"
    if text_key not in st.session_state:  # Format / Load backup put their text here
        st.session_state[text_key] = original
    text = st.text_area(name, height=480, key=text_key, label_visibility="collapsed")
    changed = text != original

    error = validate_config(name, text) if changed and text.strip() else None
    if error:
        st.error(error)
    elif changed:
        st.caption("⚠️ Unsaved changes.")

    c1, c2, c3, c4 = st.columns(4)
    if c1.button("💾 Save file", type="primary", width="stretch",
                 disabled=not changed or bool(error) or not text.strip()):
        write_file_with_backup(name, text if text.endswith("\n") else text + "\n")
        for key in CONFIG_FILES[name][2]:
            st.session_state.pop(key, None)
        if name == "app_settings.json":
            reset_slot_widgets()
        clear_event_caches()
        st.session_state.raw_version += 1
        flash(f"Saved {name}" + (f" (previous version kept as {name}.bak)." if exists else "."))
        st.rerun()
    if c2.button("↩️ Discard changes", width="stretch", disabled=not changed):
        st.session_state.raw_version += 1
        st.rerun()
    if c3.button("🧹 Format JSON", width="stretch",
                 disabled=not name.endswith(".json") or bool(error) or not text.strip(),
                 help="Indent consistently. Doesn't save."):
        st.session_state.raw_version += 1
        st.session_state[f"raw_text_{name}_{st.session_state.raw_version}"] = (
            json.dumps(json.loads(text), indent=2 if name != "calendars.json" else 4, ensure_ascii=False) + "\n"
        )
        st.rerun()
    c4.download_button("⬇️ Download", text.encode("utf-8"), name, width="stretch", disabled=not text)

    if os.path.exists(name + ".bak"):
        with st.expander(f"🕘 Backup ({name}.bak)"):
            with open(name + ".bak", "r", encoding="utf-8") as f:
                backup = f.read()
            st.code(backup, language="json" if name.endswith(".json") else None)
            if st.button("Load the backup into the editor", disabled=backup == text):
                st.session_state.raw_version += 1
                st.session_state[f"raw_text_{name}_{st.session_state.raw_version}"] = backup
                st.rerun()


with tab_raw:
    render_raw_tab()
