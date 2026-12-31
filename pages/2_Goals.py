import re
import streamlit as st
import pandas as pd
import altair as alt
from utils import (
    CHART_WIDTH,
    load_events_for_page, build_events_df, render_accuracy_settings,
    load_goals, split_paused_goals, save_goals, render_goal_progress, render_next_goal_progress, goal_type_label, GOAL_TYPE_LABELS,
    load_tag_occurrences, load_tag_groups, load_app_settings, slot_blocker, evaluate_goals, goal_estimate_kind,
    sort_key_col, sortable_table,
)
from analysis import (
    PERIODS, format_goal_amount, goal_unit, goal_unit_suffix, name_matches, goal_status_sort, goal_target_text, goal_target_value, is_tag_goal, period_label, slots_to_ics, suggest_goal_slots,
)

st.set_page_config(page_title="Goals", layout="wide")
st.title("🎯 Goals")
st.caption(
    "Set daily, weekly or monthly targets and see whether you hit them: hours per calendar or "
    "category or of events by name, or how often a tag or tag group (from the Tags page) occurs. "
    "Weeks run Monday–Sunday."
)

all_events, source_type = load_events_for_page("goals")
accuracy = render_accuracy_settings("goals")
with st.spinner("Processing calendar data..."):
    df = build_events_df(all_events, accuracy)

goals = load_goals()
active_goals, paused_goals = split_paused_goals(goals)
tags = load_tag_occurrences()
tag_groups = load_tag_groups()
calendars = sorted(df["calendar"].dropna().unique().tolist())
categories = sorted(df["category"].dropna().unique().tolist()) if source_type == "json" else []
tag_names = sorted(tags["tag"].unique().tolist())
group_names = [g["name"] for g in tag_groups]
known_names = {"calendar": calendars, "category": categories, "tag": tag_names, "tag_group": group_names}
# Event goals match event names like the Search page, so any text is a target.
event_patterns = sorted({g["name"] for g in goals if g["type"] == "event"}
                        | set(st.session_state.get("goal_event_patterns", [])))


# Calendars, categories, tags and groups can share a name, so the picker
# shows the type with every entry and the type is derived from the choice.
def target_label(goal_type, name):
    return f"{goal_type_label(goal_type)} · {name}"


target_of = {}
for goal_type, names in known_names.items():
    target_of.update({target_label(goal_type, n): (goal_type, n) for n in names})
target_of.update({target_label("event", p): ("event", p) for p in event_patterns})
# Keep saved goals whose calendar/category no longer exists visible, so
# saving reports them instead of silently dropping them.
for g in goals:
    target_of.setdefault(target_label(g["type"], g["name"]), (g["type"], g["name"]))

# --- Edit goals ---
with st.expander("✏️ Edit goals", expanded=not goals):
    st.caption(
        "**Min** = at least, **Max** = at most: hours for 📅 calendars and 🗂️ categories, number of "
        "times or days for 🏷️ tags and 🔖 tag groups (e.g. ☕ Coffee · day · times · Max 2, or 🍷 Alcohol · week · "
        "days · Max 2, where 3 drinks on one day count as 1), hours or times for 🔍 event names "
        "(e.g. 🔍 Gym · week · times · Min 3). Choose with **Count**. Fill one or both. Add rows "
        "at the bottom, delete by selecting a row and pressing Delete. Tag groups are edited on the Tags page."
    )
    editor_df = pd.DataFrame(
        [{"target": target_label(g["type"], g["name"]), "period": g["period"],
          "unit": goal_unit(g), "min": g["min"], "max": g["max"]} for g in goals],
        columns=["target", "period", "unit", "min", "max"],
    ).astype({"target": "object", "period": "object", "unit": "object", "min": "float", "max": "float"})
    edited = st.data_editor(
        editor_df,
        num_rows="dynamic",
        hide_index=True,
        width="stretch",
        key="goals_editor",
        column_config={
            "target": st.column_config.SelectboxColumn(
                "Target", options=list(target_of), required=True, width="large",
                help="📅 = a single calendar, 🗂️ = a category (all calendars with that category), "
                     "🔍 = events whose name matches (add one below), "
                     "🏷️ = a tag, 🔖 = a tag group from the Tags page",
            ),
            "period": st.column_config.SelectboxColumn("Per", options=list(PERIODS), required=True, default="week"),
            "unit": st.column_config.SelectboxColumn(
                "Count", options=["hours", "times", "days"], default="hours",
                help="Hours spent, how many times, or on how many days. 🔍 Event names can count either (times = matching events, "
                     "the same event in two calendars once); 📅 calendars and 🗂️ categories count hours, "
                     "🏷️ tags and 🔖 tag groups count times, or days (a day counts once, however often the "
                     "tag occurs and whatever its weight, except weight 0).",
            ),
            "min": st.column_config.NumberColumn("Min", min_value=0.0, step=0.5,
                                                 help="Hours, times or days, see Count"),
            "max": st.column_config.NumberColumn("Max", min_value=0.0, step=0.5,
                                                 help="Hours, times or days, see Count"),
        },
    )

    with st.form("goal_event_pattern", clear_on_submit=True, border=False):
        pattern = st.text_input(
            "🔍 Event name target", placeholder="e.g. Gym, Piano or Z*rich",
            help="Counts the hours of every event whose name contains this text, in any calendar, ignoring "
                 "case; * is a wildcard, as on the Search page. Adds it to the Target list above; add targets "
                 "before editing rows, since adding one resets unsaved edits.",
        )
        if st.form_submit_button("➕ Add to targets") and pattern.strip():
            st.session_state["goal_event_patterns"] = sorted(
                set(st.session_state.get("goal_event_patterns", [])) | {pattern.strip()})
            st.rerun()
    if event_patterns:
        today = pd.Timestamp.now(tz=df["start"].dt.tz)
        recent = df[(df["start"] >= today - pd.Timedelta(days=365)) & (df["start"] <= today)]
        st.caption("Events matching in the last 12 months: " + ", ".join(
            f"🔍 {p}: {int(name_matches(recent['event_name'], p).sum())}" for p in event_patterns))

    if st.button("💾 Save goals"):
        new_goals, problems = [], []
        for i, row in edited.reset_index(drop=True).iterrows():
            if pd.isna(row["target"]) or row["target"] not in target_of:
                continue
            goal_type, name = target_of[row["target"]]
            goal = {
                "type": goal_type,
                "name": name,
                "period": row["period"] if isinstance(row["period"], str) else "week",
                "min": None if pd.isna(row["min"]) else float(row["min"]),
                "max": None if pd.isna(row["max"]) else float(row["max"]),
            }
            unit = row["unit"] if isinstance(row["unit"], str) else ""
            if goal_type == "event" and unit == "times":
                goal["unit"] = "times"
            elif is_tag_goal(goal) and unit == "days":
                goal["unit"] = "days"
            # Calendars and categories count hours, event names hours or
            # times; tags count times unless set to days.
            wrong_unit = (goal_type in ("calendar", "category") and unit in ("times", "days")
                          or goal_type == "event" and unit == "days")
            if (goal["type"] != "event" and goal["name"] not in known_names[goal["type"]]
                    and not split_paused_goals([goal])[1]):
                problems.append(f"Row {i + 1}: no {GOAL_TYPE_LABELS[goal['type']][1].lower()} "
                                f"named '{goal['name']}'.")
            elif wrong_unit:
                problems.append(f"Row {i + 1}: {GOAL_TYPE_LABELS[goal_type][1].lower()} goals can't count "
                                f"{unit}: 📅 calendars and 🗂️ categories count hours, 🔍 event names hours or "
                                "times, 🏷️ tags and 🔖 tag groups times or days.")
            elif goal["min"] is None and goal["max"] is None:
                problems.append(f"Row {i + 1}: set a min, a max or both.")
            elif goal["min"] is not None and goal["max"] is not None and goal["min"] > goal["max"]:
                problems.append(f"Row {i + 1}: min is larger than max.")
            else:
                new_goals.append(goal)
        if problems:
            for p in problems:
                st.error(p)
        else:
            save_goals(new_goals)
            st.success(f"Saved {len(new_goals)} goal(s).")
            st.rerun()

if not goals:
    st.info("No goals yet. Add one above, e.g. Sport · week · Min 4, 🔍 Gym · week · Min 3 or "
            "☕ Coffee · day · Max 2.")
    st.stop()

if paused_goals:
    st.info("⏸️ Paused, because their calendars are hidden or deactivated in Settings → 📅 Calendars: "
            + ", ".join(target_label(g["type"], g["name"]) for g in paused_goals) + ".")
if not active_goals:
    st.stop()

# --- Overview ---
now = pd.Timestamp.now(tz=df["start"].dt.tz)
app_settings = load_app_settings()
history_weeks = st.slider(
    "History to evaluate (weeks)", 4, 104, int(app_settings.get("goals_history_weeks", 12) or 12),
    help="The same span for every goal: 12 weeks = 84 days for daily goals, 12 weeks for weekly goals and "
         "3 months for monthly goals. Only complete days, weeks and months count. The default is set in "
         "Settings → 📊 Data & display.",
)

with st.spinner("Evaluating goals..."):
    results = evaluate_goals(df, active_goals, now, tags=tags, groups=tag_groups, history_weeks=history_weeks)

view = st.radio(
    "Show", ["current", "next"], horizontal=True, key="goals_view",
    format_func={"current": "This period", "next": "Next period (plan it)"}.get,
    help="Next period = tomorrow for daily goals, next week for weekly goals and next month for monthly goals: "
         "what's booked so far, how much is still missing and free slots to close the gap.",
)
planning = view == "next"

if planning:
    st.subheader("Next Period")
    for goal, r in results:
        render_next_goal_progress(goal, r)
    for goal, r in results:
        if r["next"].get("estimate_note"):
            st.caption(r["next"]["estimate_note"])
    overview = pd.DataFrame([{
        "Goal": target_label(g["type"], g["name"]),
        "Target": f"{goal_target_text(g)} / {g['period']}",
        sort_key_col("Target"): goal_target_value(g),
        "Period": period_label(g["period"], r["next"]["period_start"]),
        "Booked": (f"~{format_goal_amount(g, r['next']['expected'])} expected" if "expected" in r["next"]
                   else format_goal_amount(g, r["next"]["booked"])),
        sort_key_col("Booked"): r["next"].get("expected", r["next"]["booked"]),
        "Status": r["next"]["status_label"],
        sort_key_col("Status"): goal_status_sort(g, r["next"]["status"],
                                                 r["next"].get("expected", r["next"]["booked"])),
    } for g, r in results])
    st.dataframe(sortable_table(overview), width="stretch", hide_index=True)
    st.caption("Booked = events already in your calendars for the next period. Future calendars are usually "
               "incomplete, so this is what's booked so far, not a forecast. Sleep and Oura activity goals add "
               "an estimate from the last 4 weeks for every night or day.")
else:
    st.subheader("This Period")
    for goal, r in results:
        render_goal_progress(goal, r)
    for goal, r in results:
        if r.get("estimate_note"):
            st.caption(r["estimate_note"])

    overview = pd.DataFrame([{
        "Goal": target_label(g["type"], g["name"]),
        "Target": f"{goal_target_text(g)} / {g['period']}",
        sort_key_col("Target"): goal_target_value(g),
        "Done": format_goal_amount(g, r["done"]),
        sort_key_col("Done"): r["done"],
        "Booked": (f"~{format_goal_amount(g, r['expected'])} expected" if "expected" in r
                   else format_goal_amount(g, r["booked"])),
        sort_key_col("Booked"): r.get("expected", r["booked"]),
        "Status": r["status_label"],
        sort_key_col("Status"): goal_status_sort(g, r["status"], r.get("expected", r["booked"])),
        "Streak": f"{r['streak']} {g['period']}{'s' if r['streak'] != 1 else ''}",
        sort_key_col("Streak"): r["streak"],
        "Hit rate": f"{r['met_count']}/{r['history_count']}" if r["history_count"] else "—",
        sort_key_col("Hit rate"): r["met_count"] / r["history_count"] if r["history_count"] else None,
    } for g, r in results])
    st.dataframe(sortable_table(overview), width="stretch", hide_index=True)
    st.caption("Done = hours (or tags, or days with the tag) already passed this period, Booked = done plus events still scheduled; "
               "for sleep and Oura activity goals, plus an estimate from the last 4 weeks of what isn't recorded "
               "yet. Streak and hit rate count complete periods only. Tags are read from the local cache; "
               "🔄 Sync Calendars updates them too unless Sync is limited to the page's calendars.")

# --- Free-slot suggestions ---
st.subheader("💡 Suggested slots")
# Sleep and Oura activity are recorded after the fact, not planned in free slots.
time_min_goals = [g for g, r in results if not is_tag_goal(g) and g["min"] is not None and "expected" not in r
                  and goal_estimate_kind(df, g, app_settings) is None]
if not time_min_goals:
    st.caption("Suggestions are made for calendar, category and event name goals with a Min "
               "(not for sleep or Oura activity, which are recorded after the fact).")
else:
    # Suggestions follow the view: the rest of this period, or the next one.
    plan = "next" if planning else "current"
    st.caption("For the next day, week or month." if planning else
               "For the rest of this day, week or month. Switch to **Next period** above to plan the next one.")
    slot_settings = app_settings
    # Blocking uses every event (long and free ones too): the free-slot
    # settings decide what blocks, not the data-accuracy rules.
    raw_df = build_events_df(all_events, {"long_events": "include", "ignore_free_events": False}, wake_day=False)
    with st.spinner("Looking for free time..."):
        blocked_for, nights_for = slot_blocker(slot_settings, now, time_events=raw_df)
        plans = suggest_goal_slots(
            df, time_min_goals, now, blocked_for, plan=plan,
            min_minutes=slot_settings["slots_min_minutes"],
            buffer_minutes=slot_settings["slots_buffer_minutes"],
            max_slots=slot_settings["slots_max_per_goal"],
        )
    if slot_settings["slots_sleep_mode"] != "none" and not nights_for(now, now + pd.Timedelta(days=7)):
        st.warning("No sleep found for the coming nights, so night-time counts as free. Check the sleep "
                   "settings in Settings → 💡 Free slots (calendar, event names, usual sleep times) and sync.")
    if not plans:
        st.success("Every goal with a Min is reached or covered by booked events, nothing to plan.")
    all_items = []
    for p in plans:
        goal = p["goal"]
        name = goal["name"]
        st.markdown(f"**{target_label(goal['type'], name)}** · {format_goal_amount(goal, p['need'])} to go "
                    f"({format_goal_amount(goal, p['booked'])} of {goal_target_text(goal)} booked "
                    f"{'for ' + period_label(goal['period'], p['period_start']) if plan == 'next' else 'so far'})")
        if p["slots"]:
            st.dataframe(sortable_table(pd.DataFrame([{
                "Day": f"{s['start']:%a %d.%m.}",
                sort_key_col("Day"): s["start"],
                "Time": f"{s['start']:%H:%M}–{s['end']:%H:%M}",
                "Length": f"{s['minutes'] / 60:g}h",
                sort_key_col("Length"): s["minutes"],
                "Why": s["reason"],
            } for s in p["slots"]])), hide_index=True, width="stretch")
            items = [(name, s) for s in p["slots"]]
            all_items += items
            st.download_button(f"📥 Add to calendar (.ics) · {name}", slots_to_ics(items, now).encode("utf-8"),
                               re.sub(r"[^\w.-]+", "_", f"slots_{name}.ics"), "text/calendar", key=f"ics_{goal['type']}_{name}")
        if p["missing_hours"] > 1e-6:
            st.warning(f"Not enough free time found for {format_goal_amount(goal, p['missing'])}"
                       + (f" (only {p['free_hours']:.1f}h free in total)." if p["free_hours"] < p["need_hours"]
                          else f" within {slot_settings['slots_max_per_goal']} suggestion(s): raise "
                               "Suggestions per goal in Settings → 💡 Free slots for more."))
    if len(plans) > 1 and all_items:
        st.download_button("📥 Add all suggestions to calendar (.ics)", slots_to_ics(all_items, now).encode("utf-8"),
                           "slots_all.ics", "text/calendar", key="ics_all")
    st.caption("Free = not blocked by events, the weekly blocked times or sleep, with a buffer around events. "
               "Slots prefer the days and hours you usually work on a goal and are spread over different days. "
               "Change what blocks time in Settings → 💡 Free slots. The .ics files import into most calendar apps.")

# --- History per goal ---
st.subheader("History")
for goal, r in results:
    period = r["period"]
    st.markdown(f"#### {target_label(goal['type'], goal['name'])} · {goal_target_text(goal)} per {period}")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Current streak", f"{r['streak']} {period}{'s' if r['streak'] != 1 else ''}")
    c2.metric("Hit rate", f"{r['met_count'] / r['history_count'] * 100:.0f}%" if r["history_count"] else "—",
              help=f"Complete {period}s that met the goal")
    unit_suffix = goal_unit_suffix(goal)
    values = r["history"]["value"]
    c3.metric(f"Average per {period}", f"{values.mean():.1f}{unit_suffix}" if r["history_count"] else "—",
              help=f"Mean of the complete {period}s evaluated")
    c4.metric(f"Median per {period}", f"{values.median():.1f}{unit_suffix}" if r["history_count"] else "—",
              help=f"The middle {period}: half were higher, half lower. Unlike the average, one unusual "
                   f"{period} barely moves it.")

    unit = goal_unit(goal).title()
    hist = r["history"].reset_index()
    hist["state"] = hist["met"].map({True: "Met", False: "Missed"})
    # Sleep and Oura activity goals show what's expected, as in the progress bars.
    current_state = "Current (expected)" if "expected" in r else "Current (booked)"
    rows = [{"period_start": r["period_start"], "value": r.get("expected", r["booked"]), "state": current_state}]
    if planning:
        nxt = r["next"]
        rows.append({"period_start": nxt["period_start"], "value": nxt.get("expected", nxt["booked"]),
                     "state": "Next (expected)" if "expected" in nxt else "Next (booked)"})
    chart_df = pd.concat([hist[["period_start", "value", "state"]], pd.DataFrame(rows)], ignore_index=True)
    chart_df["label"] = [period_label(period, d) for d in chart_df["period_start"]]
    states = ["Met", "Missed", current_state] + ([rows[-1]["state"]] if planning else [])
    colors = ["#2e7d32", "#c62828", "#9e9e9e"] + (["#1e88e5"] if planning else [])

    bars = alt.Chart(chart_df).mark_bar().encode(
        x=alt.X("label:N", title=period.title(), sort=None, axis=alt.Axis(labelAngle=-45)),
        y=alt.Y("value:Q", title=unit),
        color=alt.Color(
            "state:N",
            title="",
            scale=alt.Scale(domain=states, range=colors),
        ),
        tooltip=[alt.Tooltip("label:N", title=period.title()), alt.Tooltip("value:Q", title=unit, format=".1f"),
                 "state:N"],
    )
    layers = [bars]
    for key, name in (("min", "Min"), ("max", "Max")):
        if goal[key] is not None:
            layers.append(
                alt.Chart(pd.DataFrame({"y": [goal[key]], "target": [name]}))
                .mark_rule(strokeDash=[4, 4], color="#555")
                .encode(y="y:Q", tooltip=["target:N", alt.Tooltip("y:Q", title=unit)])
            )
    st.altair_chart(alt.layer(*layers).properties(height=260), **CHART_WIDTH)
