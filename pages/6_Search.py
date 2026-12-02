import streamlit as st
import pandas as pd
import altair as alt
from utils import (
    load_events_for_page, build_events_df, render_accuracy_settings, select_group_mode, select_month_range,
)
from analysis import (
    WEEKDAY_ABBR, clip_to_range, name_matches, occurrence_summary, occurrences_by_period, period_label,
)

st.set_page_config(page_title="Search Events", layout="wide")
st.title("🔍 Search Events")
st.caption("Search for events by name and see how often and when they happen.")

all_events, source_type = load_events_for_page("search")
accuracy = render_accuracy_settings("search")
with st.spinner("Processing calendar data..."):
    # Real start and end times: sleep isn't moved to its wake-up day here.
    df = build_events_df(all_events, accuracy, wake_day=False)

if df.empty:
    st.warning("No events available.")
    st.stop()

group_mode = select_group_mode(source_type, "search_view_mode")
df["group"] = df[group_mode]

# --- Select date range ---
with st.spinner("Applying date filters..."):
    start_date, end_date = select_month_range(df)
    df = clip_to_range(df, start_date, end_date)

# --- Search functionality ---
st.subheader("Search")

filter_column = group_mode  # "calendar" or "category"
filter_label = group_mode.title()
available_options = sorted(df[filter_column].dropna().unique().tolist())

col1, col2 = st.columns([2, 1])
with col1:
    search_query = st.text_input(
        "Search for event name",
        placeholder="Enter event name to search...",
        help="Search is case-insensitive. Use * as wildcard (e.g., 'Z*rich' matches 'Zürich')"
    )
with col2:
    selected_options = st.multiselect(
        f"Filter by {filter_label.lower()}(s)",
        options=available_options,
        default=[],
        help=f"Leave empty to search all {filter_label.lower()}s"
    )

if not search_query.strip():
    st.info("Enter an event name above to search.")
    st.stop()

matching_events = df[name_matches(df["event_name"], search_query)].copy()
if selected_options:
    matching_events = matching_events[matching_events[filter_column].isin(selected_options)]

if matching_events.empty:
    filter_msg = f" in selected {filter_label.lower()}(s)" if selected_options else ""
    st.info(f"No events found matching '{search_query}'{filter_msg}")
    if accuracy.get("long_events") == "exclude":
        st.caption("All-day and multi-day events are excluded (⚖️ Data accuracy in the sidebar).")
    st.stop()

matching_events = matching_events.sort_values("start", ascending=False)
today = pd.Timestamp.now(tz=matching_events["start"].dt.tz).date()

# --- Summary ---
total_hours = matching_events["duration_hours"].sum()
total_events = len(matching_events)
summary = occurrence_summary(matching_events, today)

c1, c2, c3 = st.columns(3)
c1.metric("Matching Events", total_events)
c2.metric("Total Hours", f"{total_hours:.2f}")
c3.metric("Avg Duration", f"{total_hours / total_events:.2f} hrs")


def days_text(days):
    if days is None:
        return "—"
    return "today" if days == 0 else f"{days} day{'s' if days != 1 else ''}"


c1, c2, c3, c4 = st.columns(4)
last_text = "—"
if summary["last"]:
    last_text = "today" if summary["days_since"] == 0 else f"{days_text(summary['days_since'])} ago"
c1.metric("Last time", last_text, help=f"{summary['last']:%a %d.%m.%Y}" if summary["last"] else None)
c2.metric("Next booked", f"{summary['next']:%a %d.%m.%Y}" if summary["next"] else "—",
          help="The first matching event after today within the date range")
c3.metric("Usual gap", f"every {days_text(summary['usual_gap'])}" if summary["usual_gap"] else "—",
          help="Median number of days between days with a matching event, up to today")
c4.metric("Longest gap", days_text(summary["longest_gap"]),
          help="Most days between two days with a matching event, up to today")

# --- Over time ---
st.subheader("Over Time")
period = st.radio("Per", ["week", "month"], index=0 if (end_date - start_date).days <= 180 else 1,
                  horizontal=True, format_func=str.title, key="search_period")
per_period = occurrences_by_period(matching_events, period, start_date, end_date).reset_index()
per_period["label"] = [period_label(period, d) for d in per_period["period_start"]]
measure = st.radio("Show", ["events", "hours"], horizontal=True, format_func=str.title, key="search_measure")
chart = alt.Chart(per_period).mark_bar().encode(
    x=alt.X("label:N", title=period.title(), sort=None, axis=alt.Axis(labelAngle=-45)),
    y=alt.Y(f"{measure}:Q", title=measure.title()),
    tooltip=[alt.Tooltip("label:N", title=period.title()),
             alt.Tooltip("events:Q", title="Events"),
             alt.Tooltip("hours:Q", title="Hours", format=".1f")],
).properties(height=260)
st.altair_chart(chart, use_container_width=True)
active = int((per_period["events"] > 0).sum())
st.caption(f"In {active} of {len(per_period)} {period}s, on average "
           f"{per_period['events'].mean():.1f} events and {per_period['hours'].mean():.1f}h per {period}. "
           "Events count in the period they start in; hours are split at period boundaries.")

# --- When ---
st.subheader("When (Weekday × Hour)")
when = pd.DataFrame({
    "weekday": matching_events["start"].dt.weekday.map(lambda d: WEEKDAY_ABBR[d]),
    "hour": matching_events["start"].dt.hour,
})
when = when.groupby(["weekday", "hour"]).size().reset_index(name="events")
heatmap = alt.Chart(when).mark_rect().encode(
    x=alt.X("hour:O", title="Start hour", scale=alt.Scale(domain=list(range(24)))),
    y=alt.Y("weekday:N", title="", sort=WEEKDAY_ABBR, scale=alt.Scale(domain=WEEKDAY_ABBR)),
    color=alt.Color("events:Q", title="Events", scale=alt.Scale(scheme="orangered")),
    tooltip=["weekday:N", "hour:O", "events:Q"],
).properties(height=230)
st.altair_chart(heatmap, use_container_width=True)
st.caption("Number of matching events by the weekday and hour they start.")

# --- Matching events ---
st.subheader("Matching Events")
display_df = pd.DataFrame({
    "Event Name": matching_events["event_name"],
    "Calendar": matching_events["calendar"],
    "Category": matching_events["category"],
    "Start": matching_events["start"].dt.tz_localize(None),
    "End": matching_events["end"].dt.tz_localize(None),
    "Duration (hrs)": matching_events["duration_hours"].round(2),
})
st.dataframe(display_df, use_container_width=True, hide_index=True, column_config={
    "Start": st.column_config.DatetimeColumn(format="YYYY-MM-DD HH:mm"),
    "End": st.column_config.DatetimeColumn(format="YYYY-MM-DD HH:mm"),
})
if accuracy.get("long_events") != "include":
    st.caption("Durations follow ⚖️ Data accuracy in the sidebar; only the part inside the date range counts.")
else:
    st.caption("Only the part of an event inside the date range counts.")

csv = display_df.assign(Start=display_df["Start"].dt.strftime("%Y-%m-%d %H:%M"),
                       End=display_df["End"].dt.strftime("%Y-%m-%d %H:%M"))
st.download_button(
    "Download Search Results as CSV",
    csv.to_csv(index=False).encode("utf-8"),
    f"search_results_{search_query}.csv",
    "text/csv"
)
