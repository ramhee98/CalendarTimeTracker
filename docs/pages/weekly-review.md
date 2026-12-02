# 🗓️ Weekly Review

[← README](../../README.md) · [All pages](README.md) · [Configuration](../configuration.md) · [How it works](../how-it-works.md)

A one-screen weekly ritual instead of comparing four pages by eye.

![Weekly Review](../../img/weekly-review/weekly-review-overview.png)

## What you see

- **Week picker**: defaults to the last complete week; the current week is marked as in progress.
- **Headline metrics**: total hours compared with the average of the previous 4, 8 or 12 weeks, event count, busiest day, latest finish and evenings past 21:00.
- **Hours by calendar or category** next to your usual week, with the biggest changes called out.
- **🎯 Weekly goals**: the status of every weekly goal (time and tag goals) for that week. Daily and monthly goals are on the [Goals](goals.md) page.
- **📋 Planned vs Actual**: what was booked for the week before it started (or 1 or 2 weeks before) next to what it turned into, per calendar or category, e.g. "Work: planned 34h, actual 42h (+25%)". Below it, planned and actual hours of the last 12 weeks and how far weeks usually end above or below their plan. Calendars only keep what happened, so the app saves what's booked for the next 4 weeks once a day when you open it (and again after each sync) in `plan_snapshots.json`. Comparisons are therefore available from the first week after you started using this version. To save a plan on days you don't open the app, see [Saving plans without opening the app](#saving-plans-without-opening-the-app). Sleep and Oura activity calendars are left out, since they're recorded after the fact.
- **Day by day**: stacked hours per day.
- **Next week**: hours already booked compared with a typical week.
- **Markdown export**: download the review, including planned vs actual. It contains aggregates only, no event titles.

## Saving plans without opening the app

Optional. A plan is saved whenever the app is opened, and once a day with the automatic sync while the app keeps running. If you only open it now and then, the comparison falls back to the last plan saved before the week (shown as "Plan saved on"). To save one every day anyway, run this from a scheduler:

```bash
.venv/bin/python plan_snapshots.py --sync
```

`--sync` fetches all calendars first; without it the local cache is used. Example crontab entry (`crontab -e`), every day at 21:00:

```
0 21 * * * cd /path/to/CalendarTimeTracker && .venv/bin/python plan_snapshots.py --sync --log plan_snapshots.log
```

`--log` appends one timestamped line per run (and any errors) to the file instead of printing them. The file is kept below 100 KB, about 2 years of daily runs; older lines move to `plan_snapshots.log.1`, which replaces the previous one, so the two files never take more than about 200 KB.

On macOS, cron needs no extra setup for this; launchd works too. Running it several times a day is fine: the plan of the day is replaced.
