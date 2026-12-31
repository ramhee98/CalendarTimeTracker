# 🎯 Goals

[← README](../../README.md) · [All pages](README.md) · [Configuration](../configuration.md) · [How it works](../how-it-works.md)

Set targets and see whether you're living the week you intended, with free slots suggested to close the gap.

![Goals with suggested slots](../../img/goals/goals-overview.png)

## Goals

- **Targets**: a **Min**, a **Max** or both, e.g. "Sport ≥ 4h per week" or "Work ≤ 45h per week".
- **What a goal counts**:
  - 📅 a **calendar** or 🗂️ a **category**: hours
  - 🔍 an **event name**: hours of every event whose name matches, in any calendar, e.g. "🔍 Piano ≥ 2h per week" without a calendar of its own, or with **Count: times** how many matching events there are, e.g. "🔍 Gym ≥ 3× per week" (an event counts when it starts; the same event in two calendars counts once). It matches like the [Search](search.md) page: part of the name, ignoring case, `*` as wildcard (`Z*rich`). Add one with **🔍 Event name target** below the table, then pick it as a target; the caption shows how many past events of the last 12 months match, so a typo stands out.
  - 🏷️ a **tag** or 🔖 a **tag group** from the [Tags](tags.md) page: how often it occurs, e.g. "☕ Coffee ≤ 2× per day" or "🧘 Meditation ≥ 5× per week". Tag names match the Tags page (variants merged, hidden tags left out); a tag group goal follows the group's current members and weights (with Flat White = 2, "☕ Coffee ≤ 4× per day" means 4 shots). With **Count: days** a day counts once, however often the tag occurs on it and whatever its weight (tags with weight 0 still don't count), e.g. "🍷 Alcohol ≤ 2 days per week", where 3 drinks on one evening count as 1.
- **Per day, week or month**: weeks run Monday–Sunday.
- **Editing**: open **✏️ Edit goals** and pick the target from one list where every entry shows its type, so a calendar and a category with the same name can't be mixed up. Event name targets are added below the table first (before editing rows, since adding one resets unsaved edits). Goals are stored in `goals.json`.
- **Paused goals**: a goal is paused while all the calendars it counts are [hidden or deactivated](../configuration.md#hiding-or-deactivating-a-calendar).

## What you see

- **Show: This period / Next period**: switch the page between how you're doing now and planning the next day, week or month (per goal: tomorrow for daily goals, next week for weekly goals, next month for monthly goals). The progress bars, the table, the 💡 suggested slots and the History chart all follow the choice.
- **This period**: done (already passed) vs booked (done plus events still scheduled), with a status: reached, on track, behind, over budget.
- **Next period**: what's booked so far (future calendars are usually incomplete, so it's not a forecast), with a status: booked enough, Xh still to plan, booked over budget. Sleep and Oura activity goals show the expected total from their estimate instead.
- **😴 Sleep goals**: sleep isn't booked ahead, so goals for your sleep calendar (the one chosen in [Settings → 💡 Free slots](settings.md#-free-slots), or a calendar named "sleep" or "schlaf") show the **expected** total instead: done plus your usual sleep for every night not recorded yet, including last night if your tracker hasn't added it yet. How nights are estimated is set in [Settings → 📊 Data & display](settings.md#-data--display): your usual sleep (default), your go_to_bed bedtime plan, your usual bedtime with the planned wake-up time, or not at all. The same section chooses whether sleep goals count time in bed or actual sleep (shown as "actual sleep" next to the goal). Usual sleep is the median bedtime and wake-up time of that night of the week over the last 4 weeks; with fewer than 3 nights, weeknights or Fri/Sat nights are used together, and without recent sleep the latest 4 weeks with data. A caption shows the times used. [Home](home.md) and the [Weekly Review](weekly-review.md) show sleep goals the same way. Every night, recorded or estimated, counts in full on the day you woke up, so a Sunday-to-Monday night belongs to the week that starts on Monday and isn't split at midnight (the same as on every other page). Only timed sleep events count, so all-day summaries such as oura-sleep-ical's "💤 Sleep Summary" don't add 24h. Streaks and hit rate only count recorded sleep, and sleep goals get no slot suggestions.
- **👟 Oura activity goals**: for calendars from [oura-activity-ical](https://github.com/ramhee98/oura-activity-ical) (recognised by their event IDs, whatever the calendar is called), workouts are only recorded after the fact. The expected total adds your average workout hours per weekday of the last 4 weeks for every day left in the period, and for today the average minus what's already recorded. The all-day daily and monthly summaries aren't counted, only workouts. Like sleep, the same numbers show on Home and in the Weekly Review, and these goals get no slot suggestions.
- **History**: a bar chart of past periods (met / missed) with the target lines, the current period in grey (expected for sleep and Oura activity goals) and, when planning, the next period in blue, the current streak, hit rate, average and median (the median shows a typical period, unaffected by a single unusual one). The history slider sets how many weeks are evaluated, the same span for every goal: 12 weeks are 84 days for daily goals, 12 weeks for weekly goals and 3 months for monthly goals (its default is set in [Settings → 📊 Data & display](settings.md#-data--display)).
- Progress bars for every goal also appear at the top of [Home](home.md), and weekly goals in the [Weekly Review](weekly-review.md).

## 🔔 Reminder on every page

When a goal with a **Min** is behind even with what's booked (for sleep and Oura activity goals: with what's expected), a reminder shows at the top of the other pages once there's not much of the period left: the last 10 hours of a day, the last 4 days of a week or the last 10 days of a month. For example "🎯 1 goal is behind, even with what's booked: 🔍 **gym** 1× short this week (3 days left)". Free slots to catch up are listed under 💡 Suggested slots on this page. Sleep goals count the nights still to sleep instead, e.g. "(3 nights left)" on a Thursday, since Sunday night already belongs to next week (nights count on their wake-up day); once no night is left, they no longer show up.

It isn't shown on Home and Goals, which show every goal anyway, nor on the setup pages. Turn it off in [Settings → 📊 Data & display](settings.md#-data--display). It's updated every 10 minutes and after a sync.

## 💡 Suggested slots

For every calendar, category or event name goal with a **Min** (except sleep and Oura activity goals) that booked events don't cover yet, the page suggests free slots that would close the gap:

- in the rest of this day, week or month, or in the next one when the page shows **Next period**
- for event name goals counting times, one slot of your usual session length per missing time
- preferring the weekdays and hours you usually spend on that goal, spread over different days
- with a reason for each slot, e.g. "Free, you often do this on Sundays and usually around 19:00"
- as an **.ics download** per goal (or all at once) to import into your calendar app

What counts as busy is set in [Settings → 💡 Free slots](settings.md#-free-slots): blocking calendars, fixed weekly blocks, sleep, slot length, buffer and number of suggestions. If a sleep source is set but no nights are found, the page warns that night-time counts as free.
