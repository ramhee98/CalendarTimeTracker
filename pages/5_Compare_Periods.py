import streamlit as st
from utils import events_frame, CHART_WIDTH, clear_event_caches, default_view_index, load_all_events, load_all_events_from_cache, render_accuracy_settings, apply_accuracy_settings, render_health_banner, sort_key_col, sortable_table, render_goal_banner
from analysis import clip_to_range
import pandas as pd
import altair as alt
import calendar
from datetime import date, timedelta

st.set_page_config(page_title="Compare Periods", layout="wide")
st.title("Compare Periods")
render_health_banner()
render_goal_banner()
st.caption("Compare your time spending between two date ranges side by side.")

# --- Cache management ---
col1, col2, col3 = st.columns([2, 1, 1])
with col2:
    if st.button("⚡ Quick Load", help="Load instantly from local cache"):
        st.session_state.force_refresh_compare = False
        st.rerun()
with col3:
    if st.button("🔄 Sync Calendars", help="Fetch latest data from calendar URLs"):
        clear_event_caches()
        st.session_state.force_refresh_compare = True
        st.rerun()

# --- Load events ---
force_refresh = st.session_state.get("force_refresh_compare", False)
if force_refresh:
    st.session_state.force_refresh_compare = False
    with st.spinner("Fetching latest calendar data from URLs..."):
        all_events, source_type = load_all_events()
else:
    with st.spinner("Loading calendar data from cache..."):
        all_events, source_type = load_all_events_from_cache()
        if not all_events:
            with st.spinner("No cache found, fetching from URLs..."):
                all_events, source_type = load_all_events()

if not all_events:
    st.warning("No events available.")
    st.stop()

with st.spinner("Processing calendar data..."):
    # Local times, display names, duplicates dropped: as on every page.
    df = events_frame(all_events)
    df = apply_accuracy_settings(df, render_accuracy_settings("compare"))

# --- View selector ---
if source_type == "json":
    group_mode = st.selectbox(
        "View data by",
        options=["calendar", "category"],
        index=default_view_index(),
        format_func=str.title,
        key="compare_view_mode"
    )
else:
    group_mode = "calendar"

df["group"] = df[group_mode]

# --- Preset helpers ---
today = date.today()
this_monday = today - timedelta(days=today.weekday())


def a_year_earlier(d):
    """The same day a year earlier (28 Feb for 29 Feb)."""
    try:
        return d.replace(year=d.year - 1)
    except ValueError:
        return d.replace(year=d.year - 1, day=28)


presets = {
    "This week vs last week": {
        "a_start": today - timedelta(days=today.weekday(), weeks=1),
        "a_end": today - timedelta(days=today.weekday()) - timedelta(days=1),
        "b_start": today - timedelta(days=today.weekday()),
        "b_end": today,
    },
    "This month vs last month": {
        "a_start": (today.replace(day=1) - timedelta(days=1)).replace(day=1),
        "a_end": today.replace(day=1) - timedelta(days=1),
        "b_start": today.replace(day=1),
        "b_end": today,
    },
    "This month vs same month last year": {
        "a_start": today.replace(day=1, year=today.year - 1),
        # Last day of this month last year (was incorrectly the 1st of the
        # following month, spilling an extra day into the next month).
        "a_end": today.replace(
            day=calendar.monthrange(today.year - 1, today.month)[1],
            year=today.year - 1,
        ),
        "b_start": today.replace(day=1),
        "b_end": today,
    },
    # Complete weeks, so neither side has a week still in progress.
    "Last 4 weeks vs the 4 weeks before": {
        "a_start": this_monday - timedelta(weeks=8),
        "a_end": this_monday - timedelta(weeks=4, days=1),
        "b_start": this_monday - timedelta(weeks=4),
        "b_end": this_monday - timedelta(days=1),
    },
    "Last 30 days vs the 30 days before": {
        "a_start": today - timedelta(days=59),
        "a_end": today - timedelta(days=30),
        "b_start": today - timedelta(days=29),
        "b_end": today,
    },
    "This year to date vs same period last year": {
        "a_start": date(today.year - 1, 1, 1),
        "a_end": a_year_earlier(today),
        "b_start": date(today.year, 1, 1),
        "b_end": today,
    },
    "Last year vs the year before": {
        "a_start": date(today.year - 2, 1, 1),
        "a_end": date(today.year - 2, 12, 31),
        "b_start": date(today.year - 1, 1, 1),
        "b_end": date(today.year - 1, 12, 31),
    },
    "Custom": None,
}

min_date = df["start"].min().date()
max_date = df["start"].max().date()


def clamp(d):
    """Keep a date inside the data range (st.date_input raises otherwise)."""
    return min(max(d, min_date), max_date)


DATE_KEYS = ("a_start", "a_end", "b_start", "b_end")


def apply_preset():
    """Set the four dates from the chosen preset. The date inputs are keyed,
    so a changed `value=` alone would be ignored after the first render."""
    chosen = presets[st.session_state["compare_preset"]]
    if chosen:  # "Custom" keeps the dates as they are
        for k in DATE_KEYS:
            st.session_state[k] = clamp(chosen[k])


preset = st.selectbox("Quick presets", list(presets.keys()), index=0, key="compare_preset", on_change=apply_preset)
defaults = presets[preset]
for k in DATE_KEYS:
    if k not in st.session_state:
        st.session_state[k] = clamp(defaults[k]) if defaults else (min_date if k.endswith("start") else max_date)
    else:
        st.session_state[k] = clamp(st.session_state[k])

st.subheader("Select Two Periods to Compare")
col_a, col_b = st.columns(2)

with col_a:
    st.markdown("**Period A**")
    a_col1, a_col2 = st.columns(2)
    with a_col1:
        a_start = st.date_input("Start", min_value=min_date, max_value=max_date, key="a_start")
    with a_col2:
        a_end = st.date_input("End", min_value=min_date, max_value=max_date, key="a_end")

with col_b:
    st.markdown("**Period B**")
    b_col1, b_col2 = st.columns(2)
    with b_col1:
        b_start = st.date_input("Start", min_value=min_date, max_value=max_date, key="b_start")
    with b_col2:
        b_end = st.date_input("End", min_value=min_date, max_value=max_date, key="b_end")

if a_start > a_end or b_start > b_end:
    st.warning("Start date must be before end date for both periods.")
    st.stop()


# --- Filter data for each period ---
# Only the part of each event inside the period counts, so a trip that
# straddles the boundary isn't counted fully in both periods.
df_a = clip_to_range(df, a_start, a_end)
df_b = clip_to_range(df, b_start, b_end)

if df_a.empty and df_b.empty:
    st.info("No events found in either period.")
    st.stop()

# --- Summary metrics ---
st.subheader("Summary")

# Inclusive day count: filter_period includes both endpoints, so a
# Mon..Sun range spans 7 days, not (end - start).days == 6.
days_a = max((a_end - a_start).days + 1, 1)
days_b = max((b_end - b_start).days + 1, 1)

total_a = df_a["duration_hours"].sum()
total_b = df_b["duration_hours"].sum()
events_a = len(df_a)
events_b = len(df_b)

m1, m2, m3 = st.columns(3)
m1.metric("Total Hours", f"{total_b:.1f}h", delta=f"{total_b - total_a:+.1f}h vs Period A")
m2.metric("Total Events", events_b, delta=f"{events_b - events_a:+d} vs Period A")
m3.metric(
    "Avg Hours/Day",
    f"{total_b / days_b:.1f}h",
    delta=f"{total_b / days_b - total_a / days_a:+.1f}h vs Period A",
)
# A leap year (366 vs 365 days) is close enough.
if max(days_a, days_b) / min(days_a, days_b) > 1.01:
    st.caption(f"Period A has {days_a} days and period B {days_b}, so totals aren't directly comparable: "
               "compare the hours per day, or pick a preset with periods of the same length.")

# --- Side-by-side bar chart ---
st.subheader(f"Hours by {group_mode.title()}")

agg_a = df_a.groupby("group")["duration_hours"].sum().reset_index()
agg_a["period"] = f"A: {a_start} → {a_end}"

agg_b = df_b.groupby("group")["duration_hours"].sum().reset_index()
agg_b["period"] = f"B: {b_start} → {b_end}"

combined = pd.concat([agg_a, agg_b], ignore_index=True)

if not combined.empty:
    bar_chart = (
        alt.Chart(combined)
        .mark_bar()
        .encode(
            # labelOverlap=False: Vega otherwise hides every other name.
            x=alt.X("group:N", title=group_mode.title(), axis=alt.Axis(labelAngle=-45, labelOverlap=False)),
            y=alt.Y("duration_hours:Q", title="Hours"),
            color=alt.Color("period:N", title="Period"),
            xOffset="period:N",
            tooltip=["group:N", "period:N", alt.Tooltip("duration_hours:Q", format=".1f")],
        )
        .properties(width=700, height=400)
    )
    st.altair_chart(bar_chart, **CHART_WIDTH)

# --- Delta table ---
st.subheader("Detailed Comparison")

all_groups = sorted(set(agg_a["group"].tolist() + agg_b["group"].tolist()))

rows = []
for g in all_groups:
    hours_a = agg_a.loc[agg_a["group"] == g, "duration_hours"].sum()
    hours_b = agg_b.loc[agg_b["group"] == g, "duration_hours"].sum()
    diff = hours_b - hours_a
    pct = ((hours_b - hours_a) / hours_a * 100) if hours_a > 0 else None
    rows.append({
        group_mode.title(): g,
        "Period A (h)": round(hours_a, 1),
        "Period B (h)": round(hours_b, 1),
        "Δ Hours": round(diff, 1),
        "Δ %": f"{pct:+.0f}%" if pct is not None else "—",
        sort_key_col("Δ %"): pct,
    })

delta_df = pd.DataFrame(rows)
st.dataframe(sortable_table(delta_df), width="stretch", hide_index=True)

# --- Per-day trend within each period ---
with st.expander("📈 Daily breakdown within each period"):
    daily_a = df_a.groupby(df_a["start"].dt.date)["duration_hours"].sum().reset_index()
    daily_a.columns = ["date", "hours"]
    daily_a["period"] = "Period A"

    daily_b = df_b.groupby(df_b["start"].dt.date)["duration_hours"].sum().reset_index()
    daily_b.columns = ["date", "hours"]
    daily_b["period"] = "Period B"

    daily_combined = pd.concat([daily_a, daily_b], ignore_index=True)
    daily_combined["date"] = pd.to_datetime(daily_combined["date"])

    if not daily_combined.empty:
        daily_chart = (
            alt.Chart(daily_combined)
            .mark_line(point=True)
            .encode(
                x=alt.X("date:T", title="Date"),
                y=alt.Y("hours:Q", title="Hours"),
                color=alt.Color("period:N", title="Period"),
                tooltip=["date:T", "hours:Q", "period:N"],
            )
            .properties(width=700, height=300)
        )
        st.altair_chart(daily_chart, **CHART_WIDTH)
    else:
        st.info("No daily data to display.")
