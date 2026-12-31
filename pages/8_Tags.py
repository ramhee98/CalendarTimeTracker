from datetime import date

import altair as alt
import pandas as pd
import streamlit as st

from analysis import (
    apply_tag_groups, default_chart_labels, drop_tags, merge_tag_variants, period_label, resolve_tag_groups, suggest_tag_groups, suggest_tag_groups_by_name,
    tag_counts_by_period, TAG_AVERAGES,
    tag_group_members, tag_occurrences, tag_summary, weighted_members, member_text,
)
from utils import (
    events_frame,
    CHART_WIDTH,
    CALENDAR_STATUSES, load_app_settings, load_calendar_urls, load_events_for_page, load_tag_groups,
    save_tag_groups, select_month_range, sort_key_col, sortable_table,
)

st.set_page_config(page_title="Tags", layout="wide")
st.title("🏷️ Tags")
st.caption("Count markers from tag calendars, such as Oura tags (☕ Coffee, 🍺 Beer). "
           "Tag calendars are never counted as time.")

for msg in st.session_state.pop("tags_flash", []):
    st.success(msg)

settings = load_app_settings()

calendars, _ = load_calendar_urls()
tag_calendars = [c for c in (calendars or []) if c.get("type") == "tags"]
if not tag_calendars and any(c["type"] == "tags" for c in load_calendar_urls(statuses=CALENDAR_STATUSES)[0] or []):
    st.info("Your tag calendars are hidden or deactivated. Set their **Status** to `active` in "
            "Settings → 📅 Calendars to see them here.")
    st.stop()
if not tag_calendars:
    st.info(
        "No tag calendars configured yet. Add a calendar of markers, for example from "
        "[oura-tags-ical](https://github.com/ramhee98/oura-tags-ical), and set its **Type** to `tags` "
        "on the Settings page (or add `\"type\": \"tags\"` to it in `calendars.json`)."
    )
    st.stop()

all_events, _ = load_events_for_page("tags", kind="tags", stop_if_empty=False)
if not all_events:
    st.warning("No tag events cached yet. Press 🔄 Sync Calendars to fetch them.")
    st.stop()

with st.spinner("Processing tags..."):
    # Local times, display names, duplicates dropped: as on every page.
    df = events_frame(all_events)
    occ = tag_occurrences(df)
    if settings["tags_merge_variants"]:
        occ = merge_tag_variants(occ)
    hidden_count = occ["tag"].nunique()
    occ = drop_tags(occ, settings["tags_hidden"])
    hidden_count -= occ["tag"].nunique()

if occ.empty:
    st.warning("The tag calendars contain no tag events.")
    st.stop()

if len(tag_calendars) > 1:
    names = sorted(occ["calendar"].unique())
    preferred = [n for n in settings["tags_default_calendars"] if n in names]
    chosen = st.multiselect("Tag calendars", names, default=preferred or names)
    occ = occ[occ["calendar"].isin(chosen)]
    if occ.empty:
        st.info("Select at least one tag calendar.")
        st.stop()

# --- Tag groups (editor works on a draft until saved) ---
groups = load_tag_groups()
all_tags = sorted(occ["tag"].unique())
if "tag_groups_draft" not in st.session_state:
    st.session_state.tag_groups_draft = [dict(g, _id=i) for i, g in enumerate(groups)]
    st.session_state.tag_groups_next_id = len(groups)
draft = st.session_state.tag_groups_draft


def parse_weights(text):
    """({name: weight}, [errors]) from "Flat White=2, Decaf=0"."""
    weights, errors = {}, []
    for part in [p.strip() for p in str(text).split(",") if p.strip()]:
        name, sep, value = part.rpartition("=")
        name = name.strip()
        try:
            number = float(value.replace(",", "."))
        except ValueError:
            number = None
        if not sep or not name or number is None or number < 0:
            errors.append(f'"{part}" isn\'t a weight: write name=number, e.g. Flat White=2 (0 or more).')
            continue
        if number != 1:
            weights[name] = int(number) if number == int(number) else number
    return weights, errors


def _add_to_draft(group):
    draft.append(dict(group, _id=st.session_state.tag_groups_next_id))
    st.session_state.tag_groups_next_id += 1


with st.expander("🗂️ Tag groups", expanded=not groups):
    st.caption(
        "Combine tags into groups, e.g. all coffee types into ☕ Coffee. A tag joins a group if you pick it "
        "or if it matches one of the group's **keywords** exactly (comma-separated, any case, with or without "
        "the emoji): `Flat White` matches ☕️ Flat White but not ☕️ Decaf Flat White. A keyword that is just "
        "an emoji, like `☕`, matches every tag starting with it, including future ones. A tag may be in "
        "several groups and then counts in each. **Weights** say how much a tag counts in the group, matched "
        "like keywords: `Flat White=2, Doppio=2, Decaf=0` counts a flat white as 2 (e.g. shots), a decaf as "
        "0 and everything else as 1. Days with only weight-0 tags count as days without the group."
    )
    for g in list(draft):
        gid = g["_id"]
        c_name, c_tags, c_kw, c_w, c_del = st.columns([2, 3.4, 1.8, 1.8, 0.6])
        g["name"] = c_name.text_input("Name", g["name"], key=f"tg_name_{gid}", placeholder="☕ Coffee").strip()
        g["tags"] = c_tags.multiselect("Tags", sorted(set(all_tags) | set(g["tags"])), default=g["tags"],
                                       key=f"tg_tags_{gid}")
        keywords = c_kw.text_input("Keywords", ", ".join(g["keywords"]), key=f"tg_kw_{gid}", placeholder="Flat White, Cappuccino")
        g["keywords"] = [k.strip() for k in keywords.split(",") if k.strip()]
        # The typed text is kept as is, so the field doesn't reset while a
        # weight is invalid or written differently ("2.0" vs "2").
        g.setdefault("_weights_text", ", ".join(f"{k}={v:g}" for k, v in (g.get("weights") or {}).items()))
        g["_weights_text"] = c_w.text_input("Weights", g["_weights_text"], key=f"tg_w_{gid}",
                                            placeholder="Flat White=2, Decaf=0",
                                            help="name=weight, comma-separated. Unlisted tags count 1; 0 doesn't count.")
        weights, g["_errors"] = parse_weights(g["_weights_text"])
        if weights:
            g["weights"] = weights
        else:
            g.pop("weights", None)
        c_del.write("")
        if c_del.button("🗑️", key=f"tg_del_{gid}", help="Remove this group"):
            draft.remove(g)
            st.rerun()
        members = weighted_members(g, all_tags)
        st.caption(f"Matches {len(members)} tag(s): {member_text(members)}" if members else "Matches no tags yet.")
        for error in g["_errors"]:
            st.caption(f"⚠️ {error}")

    b_add, b_suggest, b_names, b_save = st.columns(4)
    if b_add.button("➕ Add group", width="stretch"):
        _add_to_draft({"name": "", "tags": [], "keywords": []})
        st.rerun()
    if b_suggest.button("💡 Suggest from emojis", width="stretch",
                        help="One group per emoji shared by two or more tags"):
        suggestions = suggest_tag_groups(all_tags, draft)
        for suggestion in suggestions:
            _add_to_draft(suggestion)
        if suggestions:
            st.rerun()
        st.info("No new suggestions: every shared emoji is already used as a keyword.")
    if b_names.button("🔤 Suggest from names", width="stretch",
                      help="One group per word or phrase shared by two or more tag names, e.g. Decaf or Flat White"):
        suggestions = suggest_tag_groups_by_name(all_tags, draft)
        for suggestion in suggestions:
            _add_to_draft(suggestion)
        if suggestions:
            st.rerun()
        st.info("No new suggestions: no other word or phrase is shared by two or more tag names.")
    if b_save.button("💾 Save groups", type="primary", width="stretch"):
        problems, names = [], set()
        for i, g in enumerate(draft, start=1):
            if not g["name"]:
                problems.append(f"Group {i}: give it a name.")
            elif g["name"] in names:
                problems.append(f"Group {i}: the name '{g['name']}' is used twice.")
            names.add(g["name"])
            if not g["tags"] and not g["keywords"]:
                problems.append(f"Group {i}: pick at least one tag or enter a keyword.")
            problems += [f"Group {i}: {error}" for error in g.get("_errors", [])]
        if problems:
            for problem in problems:
                st.error(problem)
        else:
            save_tag_groups([{k: v for k, v in g.items() if not k.startswith("_")} for g in draft])
            empty = [g["name"] for g in draft if not tag_group_members(g, all_tags)]
            st.session_state.setdefault("tags_flash", []).append(
                f"Saved {len(draft)} group(s)."
                + (f" Not matching any tag yet: {', '.join(empty)}." if empty else "")
            )
            st.rerun()
    saved_view = [{k: v for k, v in g.items() if not k.startswith("_")} for g in draft]
    if saved_view != groups:
        st.caption("⚠️ Unsaved changes: the charts below use the saved groups.")

start_date, end_date = select_month_range(occ, months=settings["tags_range_months"])  # summary events excluded
today = date.today()
raw_in_range = occ[(occ["date"] >= start_date) & (occ["date"] <= end_date)]
if raw_in_range.empty:
    st.info("No tags in the selected date range.")
    st.stop()

# --- View: single tags or groups ---
view_modes = {"grouped": "Groups + ungrouped tags", "groups": "Groups only", "tags": "Single tags"}
resolved = resolve_tag_groups(groups, all_tags)
if resolved:
    modes = list(view_modes)
    default_mode = settings["tags_default_view"]
    mode = st.radio("Show", modes, format_func=view_modes.get, horizontal=True,
                    index=modes.index(default_mode) if default_mode in modes else 0)
else:
    mode = "tags"
view = apply_tag_groups(occ, groups, mode)
in_range = view[(view["date"] >= start_date) & (view["date"] <= end_date)]
if in_range.empty:
    st.info("None of the groups has tags in the selected date range.")
    st.stop()

summary = tag_summary(view, start_date, end_date, today)
if mode != "tags":
    def _members(label):
        members = resolved.get(label)
        return member_text(members, limit=4) if members else "—"
    summary.insert(1, "Members", summary["Tag"].map(_members))
by_count = summary["Tag"].tolist()

default_selection = default_chart_labels(
    by_count, settings["tags_chart_mode"], int(settings["tags_chart_top_n"]),
    settings["tags_chart_fixed"], settings["tags_chart_fill"],
)
# The picker is rebuilt whenever its options change (other view or date
# range). Optionally carry the previous picks over instead of resetting.
remembered = st.session_state.get("tags_chart_selection")
if settings["tags_keep_selection"] and remembered is not None:
    default_selection = [label for label in remembered if label in by_count]

granularities = ["Day", "Week", "Month"]
c1, c2 = st.columns([3, 1])
with c1:
    selected = st.multiselect("Tags in the charts" if mode == "tags" else "Groups / tags in the charts",
                              by_count, default=default_selection)
with c2:
    granularity = st.radio("Count per", granularities, horizontal=True,
                           index=granularities.index(settings["tags_default_granularity"])
                           if settings["tags_default_granularity"] in granularities else 1)
if settings["tags_keep_selection"]:
    # Keep picks that aren't available right now, e.g. single tags while
    # showing groups, so switching back restores them.
    st.session_state.tags_chart_selection = selected + [
        label for label in (remembered or []) if label not in by_count and label not in selected
    ]

# --- Summary table ---
st.subheader("Summary")
shown = summary.copy()
averages = settings.get("tags_summary_averages", list(TAG_AVERAGES))
shown = shown.drop(columns=[col for key, col in TAG_AVERAGES.items() if key not in averages])
shown["Last seen"] = [f"{d:%Y-%m-%d}" if d is not None and pd.notna(d) else "—" for d in shown["Last seen"]]
last_seen_keys = [d if d is not None and pd.notna(d) else None for d in summary["Last seen"]]
st.dataframe(
    sortable_table(shown.assign(**{sort_key_col("Last seen"): last_seen_keys})),
    width="stretch",
    hide_index=True,
    column_config={
        "% of days": st.column_config.ProgressColumn("% of days", min_value=0, max_value=100, format="%.1f%%"),
        "Days since last": st.column_config.NumberColumn(
            "Days since last", help="Days since the tag was last logged, up to today: the current streak without it"),
        "Longest gap (days)": st.column_config.NumberColumn(
            "Longest gap (days)", help="Longest run of days without the tag inside the selected range"),
    },
)
st.download_button("Download summary as CSV", shown.to_csv(index=False).encode("utf-8"),
                   f"tags_{start_date}_{end_date}.csv", "text/csv")
st.caption(f"{len(raw_in_range)} tags from {start_date} to {end_date}. A multi-day tag counts once, on its first day."
           + (" A tag in several groups counts in each group." if mode != "tags" and resolved else "")
           + (" Group totals and charts use the groups' weights." if mode != "tags"
              and any(g.get("weights") for g in groups) else "")
           + (f" {hidden_count} hidden tag(s) are left out (Settings → Tags)." if hidden_count else ""))

if not selected:
    st.info("Select tags above to see their charts.")
    st.stop()

sel = in_range[in_range["tag"].isin(selected)]
tag_scale = alt.Scale(domain=selected)

# --- Trend ---
st.subheader(f"Count per {granularity.lower()}")
period = granularity.lower()
counts = tag_counts_by_period(sel, period, start_date, end_date)
counts = counts.reindex(columns=[t for t in selected if t in counts.columns], fill_value=0)
trend = counts.reset_index().melt(id_vars="period_start", var_name="tag", value_name="count")
if period == "day":
    trend["label"] = pd.to_datetime(trend["period_start"])
    x = alt.X("label:T", title="Day")
else:
    trend["label"] = [period_label(period, d) for d in trend["period_start"]]
    x = alt.X("label:N", title=granularity, sort=None, axis=alt.Axis(labelAngle=-45))
st.altair_chart(
    alt.Chart(trend).mark_line(point=True).encode(
        x=x,
        y=alt.Y("count:Q", title="Count"),
        color=alt.Color("tag:N", title="Tag", scale=tag_scale),
        tooltip=[alt.Tooltip("label", title=granularity), "tag:N", "count:Q"],
    ).properties(height=320).interactive(),
    **CHART_WIDTH,
)
with st.expander("📋 Show counts table"):
    table = counts.copy()
    table.index = [d.strftime("%Y-%m-%d") if period == "day" else period_label(period, d) for d in table.index]
    st.dataframe(table, width="stretch")

# Heatmap rows: a fixed height per tag, and never hide labels. Vega drops
# labels it thinks overlap, which with emojis happened to every other row.
ROW_HEIGHT = 30
TAG_AXIS = alt.Axis(labelOverlap=False, labelLimit=300, labelFontSize=12)

# --- Weekday pattern ---
weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
st.subheader("Weekday pattern")
by_weekday = sel.assign(count=sel["weight"]).groupby(["tag", "weekday"])["count"].sum().reset_index()
base = alt.Chart(by_weekday).encode(
    x=alt.X("weekday:N", sort=weekdays, title=""),
    y=alt.Y("tag:N", sort=selected, title="", axis=TAG_AXIS),
)
st.altair_chart(
    (base.mark_rect().encode(color=alt.Color("count:Q", title="Count", scale=alt.Scale(scheme="oranges")),
                             tooltip=["tag:N", "weekday:N", "count:Q"])
     + base.mark_text(fontSize=11).encode(text="count:Q"))
    .properties(height=alt.Step(ROW_HEIGHT)),
    **CHART_WIDTH,
)

# --- Time of day ---
st.subheader("Time of day")
timed = sel[~sel["all_day"]].dropna(subset=["hour"]).copy()
if timed.empty:
    st.caption("None of the selected tags has a time of day (all-day tags only).")
else:
    timed["hour"] = timed["hour"].astype(int)
    by_hour = timed.assign(count=timed["weight"]).groupby(["tag", "hour"])["count"].sum().reset_index()
    base = alt.Chart(by_hour).encode(
        x=alt.X("hour:O", title="Hour of day", scale=alt.Scale(domain=list(range(24)))),
        y=alt.Y("tag:N", sort=selected, title="", axis=TAG_AXIS),
    )
    st.altair_chart(
        (base.mark_rect().encode(color=alt.Color("count:Q", title="Count", scale=alt.Scale(scheme="blues")),
                                 tooltip=["tag:N", "hour:O", "count:Q"])
         + base.mark_text(fontSize=11).encode(text="count:Q"))
        .properties(height=alt.Step(ROW_HEIGHT)),
        **CHART_WIDTH,
    )
    all_day_tags = sorted(set(sel.loc[sel["all_day"], "tag"]))
    st.caption("All-day tags have no time of day and are left out here"
               + (f": {', '.join(all_day_tags)}." if all_day_tags else "."))
