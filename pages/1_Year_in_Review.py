import streamlit as st
import pandas as pd
import altair as alt
from datetime import date, timedelta
from utils import (
    CHART_WIDTH,
    load_events_for_page, build_events_df, render_accuracy_settings, select_group_mode, load_active_goals,
    load_tag_occurrences, load_tag_groups, load_app_settings, goal_estimate_kind, goal_frame, goal_counted_frame,
    long_events_mask, sleep_calendar_mask, sort_key_col, sortable_table, GOAL_TYPE_LABELS,
)
from analysis import (
    clip_between, local_midnight, hours_by_period, period_label, goal_events, goal_target_text,
    goal_periods_between, longest_run, is_tag_goal, goal_unit_suffix,
)

st.set_page_config(page_title="Year in Review", layout="wide")
st.title("🎉 Year in Review")
st.caption("Your year at a glance, compared with the year before: where the hours went, what you did most, "
           "your busiest weeks, tags and how your goals went.")

all_events, source_type = load_events_for_page("year")
accuracy = render_accuracy_settings("year")
group_mode = select_group_mode(source_type, "year_view_mode")
group_label = group_mode.title()

with st.spinner("Processing calendar data..."):
    df = build_events_df(all_events, accuracy)
    df["group"] = df[group_mode]

tz = df["start"].dt.tz
now = pd.Timestamp.now(tz=tz)
today = now.date()
years = list(range(today.year, df["start"].min().year - 1, -1))
year = st.selectbox("Year", years, format_func=lambda y: f"{y} (so far)" if y == today.year else str(y))

# The year so far for the current year (booked events still to come don't
# count), and the same span of the year before, so both compare fairly.
first = date(year, 1, 1)
last = min(date(year, 12, 31), today)
span_days = (last - first).days


def year_span(y):
    """1 Jan of year `y` up to the same calendar date as `last` (the whole
    year for a complete one). Counting `span_days` instead would end a leap
    year on 30 Dec."""
    lo = date(y, 1, 1)
    if last == date(year, 12, 31):
        return lo, date(y, 12, 31)
    try:
        return lo, last.replace(year=y)
    except ValueError:  # 29 Feb in a year without one
        return lo, date(y, 2, 28)


def in_span(lo, hi):
    """Events clipped to [lo, hi] (dates, inclusive), and not after now."""
    end = min(local_midnight(hi + timedelta(days=1), tz), now)
    return clip_between(df, local_midnight(lo, tz), end)


year_df = in_span(first, last)
prev_first, prev_last = year_span(year - 1)
prev_df = in_span(prev_first, prev_last)
has_prev = not prev_df.empty
prev_name = f"{year - 1}" + (f" (to {prev_last:%d %b})" if year == today.year else "")

if year_df.empty:
    st.info(f"No events in {year}.")
    st.stop()
if year == today.year:
    st.info(f"{year} isn't over yet: everything counts up to now and is compared with "
            f"{prev_first:%d %b %Y} – {prev_last:%d %b %Y}.")

# --- Headline ---
total = float(year_df["duration_hours"].sum())
prev_total = float(prev_df["duration_hours"].sum())
weekly = hours_by_period(year_df, "week", first, last)["hours"]
# Per day with events split at midnight, so a trip counts on each of its days.
daily = hours_by_period(year_df, "day", first, last)["hours"]
active_days = int((daily > 0).sum())
prev_active_days = int((hours_by_period(prev_df, "day", prev_first, prev_last)["hours"] > 0).sum()) if has_prev else 0


def delta_text(cur, prev, unit="h", fmt=".0f"):
    if not has_prev:
        return None
    return f"{cur - prev:+{fmt}}{unit} vs {year - 1}"


m1, m2, m3, m4, m5 = st.columns(5)
m1.metric("Hours tracked", f"{total:,.0f}h", delta=delta_text(total, prev_total), delta_color="off")
m2.metric("Events", f"{len(year_df):,}", delta=delta_text(len(year_df), len(prev_df), ""), delta_color="off")
m3.metric("Active days", active_days,
          delta=delta_text(active_days, prev_active_days, " days"),
          delta_color="off", help="Days with at least one event")
busiest_week = weekly.idxmax() if not weekly.empty and weekly.max() > 0 else None
m4.metric("Busiest week", period_label("week", busiest_week) if busiest_week else "—",
          delta=f"{weekly.max():.0f}h" if busiest_week else None, delta_color="off")
busiest_day = daily.idxmax() if not daily.empty else None
m5.metric("Busiest day", f"{busiest_day:%a %d %b}" if busiest_day else "—",
          delta=f"{daily.max():.1f}h" if busiest_day else None, delta_color="off")

# --- Hours by group vs the year before ---
st.subheader(f"Hours by {group_label}")
cur_g = year_df.groupby("group")["duration_hours"].sum()
prev_g = prev_df.groupby("group")["duration_hours"].sum()
groups = sorted(set(cur_g.index) | set(prev_g.index), key=lambda g: -cur_g.get(g, 0.0))
compare = pd.DataFrame({group_label: groups,
                        str(year): [round(float(cur_g.get(g, 0.0)), 1) for g in groups],
                        "Share": [f"{cur_g.get(g, 0.0) / total * 100:.1f}%" if total else "—" for g in groups],
                        sort_key_col("Share"): [cur_g.get(g, 0.0) for g in groups]})
if has_prev:
    compare[prev_name] = [round(float(prev_g.get(g, 0.0)), 1) for g in groups]
    compare["Δ h"] = (compare[str(year)] - compare[prev_name]).round(1)
    compare["Δ %"] = [f"{(c - p) / p * 100:+.0f}%" if p > 0 else ("new" if c > 0 else "—")
                      for c, p in zip(compare[str(year)], compare[prev_name])]
    compare[sort_key_col("Δ %")] = [(c - p) / p * 100 if p > 0 else (float("inf") if c > 0 else None)
                                    for c, p in zip(compare[str(year)], compare[prev_name])]
st.dataframe(sortable_table(compare), width="stretch", hide_index=True)

monthly = hours_by_period(year_df, "month", first, last, "group").reset_index()
monthly = monthly.melt(id_vars="period_start", var_name="group", value_name="hours")
monthly["month"] = [f"{d:%b}" for d in monthly["period_start"]]
color_mapping = df.groupby("group")["color"].first().to_dict()
shown_groups = [g for g in groups if g in color_mapping and cur_g.get(g, 0) > 0]
st.altair_chart(
    alt.Chart(monthly[monthly["hours"] > 0]).mark_bar().encode(
        x=alt.X("month:N", title="", sort=[f"{date(2000, m, 1):%b}" for m in range(1, 13)]),
        y=alt.Y("hours:Q", title="Hours"),
        color=alt.Color("group:N", title=group_label,
                        scale=alt.Scale(domain=shown_groups, range=[color_mapping[g] for g in shown_groups])),
        tooltip=["month:N", alt.Tooltip("group:N", title=group_label), alt.Tooltip("hours:Q", format=".1f")],
    ).properties(height=320),
    **CHART_WIDTH,
)

# --- Top events ---
st.subheader("What You Did Most")


def event_stats(frame):
    return frame.groupby("event_name").agg(events=("event_name", "size"), hours=("duration_hours", "sum"))


cur_e = event_stats(year_df)
prev_e = event_stats(prev_df)
top = cur_e.sort_values("hours", ascending=False).head(15).reset_index()
top_table = pd.DataFrame({"Event": top["event_name"], "Events": top["events"], "Hours": top["hours"].round(1)})
if has_prev:
    top_table[prev_name] = [round(float(prev_e["hours"].get(n, 0.0)), 1) for n in top["event_name"]]
c1, c2 = st.columns([3, 2])
with c1:
    st.dataframe(top_table, width="stretch", hide_index=True)
    st.caption("By hours, events with the same name added up. Search them on the 🔍 Search page.")
with c2:
    # New this year: names that didn't occur at all before this year.
    seen_before = set(df[df["start"] < local_midnight(first, tz)]["event_name"])
    new = cur_e[~cur_e.index.isin(seen_before) & (cur_e["events"] >= 3)].sort_values("events", ascending=False)
    st.markdown(f"**✨ New in {year}** (at least 3 times, never before)")
    if new.empty:
        st.caption("Nothing new that happened 3 times or more.")
    for name, row in new.head(8).iterrows():
        st.markdown(f"- {name}: {int(row['events'])}× · {row['hours']:.1f}h")

# Sleep would always win, so the longest event leaves the sleep calendar out.
timed = year_df[~long_events_mask(year_df, accuracy) & ~sleep_calendar_mask(year_df, accuracy)]
if not timed.empty:
    longest = timed.loc[(timed["end"] - timed["start"]).idxmax()]
    hours = (longest["end"] - longest["start"]).total_seconds() / 3600
    name = " ".join(str(longest["event_name"]).split())
    st.caption(f"⏱️ Longest timed event: **{name}** ({longest['calendar']}), "
               f"{hours:.1f}h on {longest['start']:%a %d %b}.")

# --- Tags ---
tags = load_tag_occurrences()
tag_lines = []
if not tags.empty:
    year_tags = tags[(tags["date"] >= first) & (tags["date"] <= last)]
    prev_tags = tags[(tags["date"] >= prev_first) & (tags["date"] <= prev_last)]
    if not year_tags.empty:
        st.subheader("🏷️ Tags")
        counts = year_tags["tag"].value_counts().head(12)
        prev_counts = prev_tags["tag"].value_counts()
        tag_table = pd.DataFrame({"Tag": counts.index, "Times": counts.values,
                                  "Per week": (counts.values / max(span_days + 1, 1) * 7).round(1)})
        if not prev_tags.empty:
            tag_table[prev_name] = [int(prev_counts.get(t, 0)) for t in counts.index]
        st.dataframe(tag_table, width="stretch", hide_index=True)
        tag_lines = [f"{t}: {n}×" for t, n in counts.head(5).items()]

# --- Goals ---
goals = load_active_goals()
goal_lines = []
if goals:
    st.subheader("🎯 Goals")
    tag_groups = load_tag_groups()
    settings = load_app_settings()
    rows = []
    for goal in goals:
        kind = goal_estimate_kind(df, goal, settings)
        counted = goal_counted_frame(goal_frame(df, goal, kind, settings), goal, kind)
        sub = goal_events(counted, goal, tags, tag_groups)
        # Only complete periods that have data: a goal for a calendar added in
        # spring doesn't count the months before as misses.
        if is_tag_goal(goal):
            tracked_from = tags["date"].min() if not tags.empty else None
        else:
            tracked_from = sub["start"].min().date() if not sub.empty else None
        if tracked_from is None:
            continue
        periods = goal_periods_between(goal, sub, max(first, tracked_from), min(last, today - timedelta(days=1)))
        if periods.empty:
            continue
        met = int(periods["met"].sum())
        best = longest_run(periods["met"])
        unit = goal_unit_suffix(goal)
        period = goal["period"]
        rows.append({
            "Goal": f"{GOAL_TYPE_LABELS[goal['type']][0]} {goal['name']}",
            "Target": f"{goal_target_text(goal)} / {period}",
            "Hit rate": f"{met}/{len(periods)} ({met / len(periods) * 100:.0f}%)",
            sort_key_col("Hit rate"): met / len(periods),
            "Best streak": f"{best} {period}{'s' if best != 1 else ''}",
            sort_key_col("Best streak"): best,
            "Average": f"{periods['value'].mean():.1f}{unit} / {period}",
            sort_key_col("Average"): periods["value"].mean(),
        })
        goal_lines.append(f"{goal['name']} {goal_target_text(goal)} per {period}: met {met}/{len(periods)}, "
                          f"best streak {best}")
    if rows:
        table = pd.DataFrame(rows)
        st.dataframe(sortable_table(table), width="stretch", hide_index=True)
        st.caption("Complete days, weeks and months in the year (weeks starting in it) since the goal's "
                   "calendar, category or tags have data. Today and the current week or month don't count yet.")
    else:
        st.caption(f"No complete periods with data in {year} yet.")

# --- Markdown export ---
lines = [f"# Year in Review {year}" + (" (so far)" if year == today.year else ""), ""]
lines.append(f"- **Hours tracked**: {total:,.0f}h" + (f" ({total - prev_total:+.0f}h vs {year - 1})" if has_prev else ""))
lines.append(f"- **Events**: {len(year_df):,} on {active_days} days")
if busiest_week:
    lines.append(f"- **Busiest week**: {period_label('week', busiest_week)} ({weekly.max():.0f}h)")
if busiest_day:
    lines.append(f"- **Busiest day**: {busiest_day:%a %d %b} ({daily.max():.1f}h)")
lines += ["", f"## Hours by {group_label}", ""]
for _, row in compare.head(10).iterrows():
    delta = f" ({row['Δ %']} vs {year - 1})" if has_prev else ""
    lines.append(f"- {row[group_label]}: {row[str(year)]:.0f}h, {row['Share']}{delta}")
lines += ["", "## What I Did Most", ""]
lines += [f"- {r['Event']}: {r['Hours']:.0f}h ({r['Events']}×)" for _, r in top_table.head(10).iterrows()]
if not new.empty:
    lines += ["", f"## New in {year}", ""] + [f"- {n} ({int(r['events'])}×)" for n, r in new.head(8).iterrows()]
if tag_lines:
    lines += ["", "## Tags", ""] + [f"- {t}" for t in tag_lines]
if goal_lines:
    lines += ["", "## Goals", ""] + [f"- {g}" for g in goal_lines]
st.download_button("📥 Download as Markdown", "\n".join(lines) + "\n", f"year_in_review_{year}.md", "text/markdown")
