"""What was booked for the coming weeks, as it stood on each day.

Calendars only show what a week turned into, not what was planned for it.
So once a day (see utils.record_plan_snapshot) the hours booked per calendar
for each of the next weeks are saved in plan_snapshots.json:

    {"weeks": {"2026-12-07": {"2026-12-02": {"Work": 31.5, ...}, ...}, ...}}

i.e. per week (its Monday) the plan as of every day it was recorded. Weeks
that have started keep only the snapshots `plan_as_of` can still pick, so
the file stays small.
"""
import json
import os
import threading
from datetime import date, timedelta

PLANS_FILE = "plan_snapshots.json"
# "Planned as of" choices: days before the week's Monday (0 = the last
# snapshot before the week started).
PLAN_LEADS = (0, 7, 14)
KEEP_DAYS = 730  # weeks older than this are dropped

_lock = threading.Lock()


def load_plans(path=PLANS_FILE):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) and isinstance(data.get("weeks"), dict) else {"weeks": {}}
    except (FileNotFoundError, json.JSONDecodeError):
        return {"weeks": {}}


def _as_of_date(snapshots, week_start, lead_days):
    """The latest snapshot date (ISO text) on or before `lead_days` before
    `week_start`, and always before it starts; None without one."""
    limit = week_start - timedelta(days=max(lead_days, 1))
    dates = [d for d in snapshots if date.fromisoformat(d) <= limit]
    return max(dates) if dates else None


def plan_as_of(plans, week_start, lead_days=0):
    """(snapshot date, {calendar: hours}) of the plan for the week starting
    on `week_start` as it stood `lead_days` before it (0 = just before it
    started), or (None, None) if nothing was recorded by then."""
    snapshots = plans.get("weeks", {}).get(week_start.isoformat(), {})
    when = _as_of_date(snapshots, week_start, lead_days)
    if when is None:
        return None, None
    return date.fromisoformat(when), snapshots[when]


def first_snapshot(plans):
    """Date of the earliest snapshot, or None."""
    dates = [d for snaps in plans.get("weeks", {}).values() for d in snaps]
    return date.fromisoformat(min(dates)) if dates else None


def prune_plans(plans, today):
    """Drop weeks older than KEEP_DAYS and, for weeks that have started, the
    snapshots no "planned as of" choice would pick."""
    weeks = {}
    for week, snapshots in plans.get("weeks", {}).items():
        start = date.fromisoformat(week)
        if start < today - timedelta(days=KEEP_DAYS):
            continue
        if start <= today:
            keep = {_as_of_date(snapshots, start, lead) for lead in PLAN_LEADS} - {None}
            snapshots = {d: h for d, h in snapshots.items() if d in keep}
        if snapshots:
            weeks[week] = snapshots
    return {"weeks": weeks}


def record_plans(planned, today, path=PLANS_FILE):
    """Save `planned` ({week start: {calendar: hours}}, upcoming weeks) as
    the snapshot of `today`, replacing an earlier one of the same day
    (thread-safe, atomic)."""
    try:
        with _lock:
            data = load_plans(path)
            for week, hours in planned.items():
                data["weeks"].setdefault(week.isoformat(), {})[today.isoformat()] = hours
            data = prune_plans(data, today)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1, ensure_ascii=False, sort_keys=True)
            os.replace(tmp, path)
    except OSError as e:
        print(f"[CalendarTimeTracker] Could not write {path}: {e}")


def main(argv=None):
    """Save today's plan without opening the app, e.g. daily from cron:

        .venv/bin/python plan_snapshots.py --sync

    Optional: the app saves one itself whenever it's opened."""
    import argparse
    import logging

    parser = argparse.ArgumentParser(
        description="Save what's booked for the next 4 weeks as today's plan "
                    "(Planned vs Actual on the Weekly Review).")
    parser.add_argument("--sync", action="store_true",
                        help="fetch all calendars first instead of using the local cache")
    args = parser.parse_args(argv)

    # Run from anywhere (cron): the app's files are relative to its folder.
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    import streamlit.runtime.caching.cache_data_api  # noqa: F401 (creates its logger)
    logging.getLogger("streamlit.runtime.caching.cache_data_api").setLevel(logging.ERROR)  # "No runtime found"
    from utils import sync_all_calendars_quietly, record_plan_snapshot, load_all_events_from_cache

    if args.sync:
        failed = sync_all_calendars_quietly()
        if failed:
            print(f"Could not sync: {', '.join(failed)} (their cached events are used)")
    if not load_all_events_from_cache()[0]:
        print("No cached events. Sync the calendars once in the app or use --sync.")
        return 1
    record_plan_snapshot()
    plans = load_plans()
    today = date.today().isoformat()
    weeks = sorted(w for w, snaps in plans["weeks"].items() if today in snaps)
    print(f"Saved the plan of {today} for {len(weeks)} weeks ({', '.join(weeks)}) in {PLANS_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
