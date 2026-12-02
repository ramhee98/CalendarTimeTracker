# 🗓️ Weekly Review

[← README](../../README.md) · [All pages](README.md) · [Configuration](../configuration.md) · [How it works](../how-it-works.md)

A one-screen weekly ritual instead of comparing four pages by eye.

![Weekly Review](../../img/weekly-review/weekly-review-overview.png)

## What you see

- **Week picker**: defaults to the last complete week; the current week is marked as in progress.
- **Headline metrics**: total hours compared with the average of the previous 4, 8 or 12 weeks, event count, busiest day, latest finish and evenings past 21:00.
- **Hours by calendar or category** next to your usual week, with the biggest changes called out.
- **🎯 Weekly goals**: the status of every weekly goal (time and tag goals) for that week. Daily and monthly goals are on the [Goals](goals.md) page.
- **📋 Planned vs Actual**: what was booked for the week before it started (or 1 or 2 weeks before) next to what it turned into, per calendar or category, e.g. "Work: planned 34h, actual 42h (+25%)". Below it, planned and actual hours of the last 12 weeks and how far weeks usually end above or below their plan. Calendars only keep what happened, so the app saves what's booked for the next 4 weeks once a day when you open it (and again after each sync) in `plan_snapshots.json`. Comparisons are therefore available from the first week after you started using this version. Sleep and Oura activity calendars are left out, since they're recorded after the fact.
- **Day by day**: stacked hours per day.
- **Next week**: hours already booked compared with a typical week.
- **Markdown export**: download the review, including planned vs actual. It contains aggregates only, no event titles.
