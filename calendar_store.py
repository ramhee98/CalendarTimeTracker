import os
import re
import hashlib
import itertools
import threading
import pandas as pd
from datetime import datetime, timedelta, timezone
from dateutil.rrule import rrulestr
from dateutil import parser as dtparser
from dateutil import tz as dttz

# Ensure event store directory exists
os.makedirs("data", exist_ok=True)


def expand_event_occurrences(event, horizon_days=400, max_occurrences=10000, now=None, overridden=None):
    """Expand a single ics Event into its individual occurrences.

    The ``ics`` 0.7.2 library does not expand recurrence rules, so a weekly
    meeting would otherwise be counted only once. This reads the raw RRULE
    (and best-effort EXDATE) from ``event.extra`` and materialises each
    occurrence using dateutil. Non-recurring events yield a single occurrence.

    Returns a list of ``(start_utc, end_utc, uid)`` tuples. Recurring
    occurrences get a date-suffixed uid so each occurrence is a stable,
    distinct row in the CSV cache.
    """
    start_utc = event.begin.datetime.astimezone(timezone.utc)
    end_utc = event.end.datetime.astimezone(timezone.utc)
    if getattr(event, "all_day", False):
        # All-day events arrive at UTC midnight. Converting midnight to a
        # local timezone west of UTC rolls the event onto the previous
        # calendar day. Anchor at noon UTC instead so the date is stable
        # under any realistic timezone offset.
        start_utc = start_utc.replace(hour=12, minute=0, second=0, microsecond=0)
        end_utc = end_utc.replace(hour=12, minute=0, second=0, microsecond=0)
    uid = event.uid

    # Expand in the event's own timezone so a 09:00 series stays at 09:00
    # local time across DST changes (and BYDAY is evaluated on local
    # weekdays). All-day events keep their noon-UTC anchor.
    if getattr(event, "all_day", False):
        dtstart = start_utc
        duration = end_utc - start_utc
    else:
        dtstart = event.begin.datetime
        local_end = event.end.datetime.astimezone(dtstart.tzinfo)
        # Wall-clock duration, added to each occurrence in local time.
        duration = local_end.replace(tzinfo=None) - dtstart.replace(tzinfo=None)

    rrule_line = next(
        (c.value for c in getattr(event, "extra", []) if c.name == "RRULE"), None
    )
    if not rrule_line:
        return [(start_utc, end_utc, uid)]

    if now is None:
        now = datetime.now(timezone.utc)
    horizon = now + timedelta(days=horizon_days)

    # dateutil rejects a naive UNTIL when DTSTART is timezone-aware, which is
    # always the case here. All-day series commonly use a DATE UNTIL
    # (e.g. UNTIL=20250127), so make it UTC: a DATE is inclusive of that whole
    # day, a floating DATE-TIME is treated as UTC (best effort).
    rrule_line = re.sub(r"UNTIL=(\d{8})(?=;|$)", r"UNTIL=\1T235959Z", rrule_line)
    rrule_line = re.sub(r"UNTIL=(\d{8}T\d{6})(?=;|$)", r"UNTIL=\1Z", rrule_line)

    # Collect EXDATE exclusions, matched by calendar date in the event's own
    # timezone (honouring the EXDATE's TZID) so exclusions near midnight
    # don't miss or hit the wrong occurrence.
    exdates = set()
    for c in getattr(event, "extra", []):
        if c.name == "EXDATE":
            for part in c.value.split(","):
                try:
                    ex = parse_ical_value(part, c.params, dtstart.tzinfo)
                    if isinstance(ex, datetime):
                        ex = ex.astimezone(dtstart.tzinfo).date()
                    exdates.add(ex)
                except Exception:
                    pass

    try:
        rule = rrulestr(rrule_line, dtstart=dtstart)
    except Exception:
        # Malformed rule: fall back to a single occurrence rather than crashing.
        return [(start_utc, end_utc, uid)]

    occurrences = []
    for occ_local in rule:
        occ_start = occ_local.astimezone(timezone.utc)
        if occ_start > horizon or len(occurrences) >= max_occurrences:
            break
        if occ_local.date() in exdates:
            continue
        if overridden and occ_start.date().isoformat() in overridden:
            continue  # Replaced by a RECURRENCE-ID override event
        occ_end = (occ_local + duration).astimezone(timezone.utc)
        occ_uid = f"{uid}-{occ_start.date().isoformat()}" if uid else None
        occurrences.append((occ_start, occ_end, occ_uid))

    # If the rule produced nothing in range, keep the master occurrence.
    return occurrences or [(start_utc, end_utc, uid)]

def parse_ical_value(value, params, default_tz):
    """Parse an iCal DATE or DATE-TIME property value.

    Returns a ``date`` for DATE values and an aware ``datetime`` otherwise. A
    floating DATE-TIME uses its TZID parameter, else ``default_tz``.
    """
    value = value.strip()
    if len(value) == 8:
        return datetime.strptime(value, "%Y%m%d").date()
    dt = dtparser.parse(value)
    if dt.tzinfo is None:
        tzid = (params or {}).get("TZID")
        tzinfo = dttz.gettz(tzid[0]) if tzid else None
        dt = dt.replace(tzinfo=tzinfo or default_tz)
    return dt


def recurrence_id_key(event):
    """Occurrence date key (as used in occurrence uids) that an override
    event replaces, or None if the event is not a RECURRENCE-ID override."""
    for c in getattr(event, "extra", []):
        if c.name == "RECURRENCE-ID":
            rid = parse_ical_value(c.value, c.params, event.begin.datetime.tzinfo)
            if isinstance(rid, datetime):
                rid = rid.astimezone(timezone.utc).date()
            return rid.isoformat()
    return None


# The ics library parses with one shared grammar parser, which breaks
# (wrong results, errors or a hang) when two threads parse at once. Every
# parse and expansion of ics objects holds this lock; calendars still
# download in parallel.
_ICS_LOCK = threading.RLock()

# ics 0.7.2 parses every content line with a generic TatSu grammar, which
# takes ~95% of the parse time (seconds per MB). The grammar
# (ics/grammar/contentline.ebnf) is a regular language, so one compiled regex
# gives the same name/params/value. Lines it doesn't accept go to the
# original parser, so malformed feeds raise the same errors as before.
_QSAFE = r'"[^\x00-\x08\x0A-\x1F"\x7F]*"'
_SAFE = r'[^\x00-\x08\x0A-\x1F",:;\x7F]*'
_PARAM_VALUE = f"(?:{_QSAFE}|{_SAFE})"
_PARAM_VALUES = f"{_PARAM_VALUE}(?:,{_PARAM_VALUE})*"
_CONTENT_LINE = re.compile(
    f"([a-zA-Z0-9-]+)((?:;[a-zA-Z0-9-]+={_PARAM_VALUES})*):([^\\x00-\\x08\\x0A-\\x1F\\x7F]*)"
)
_PARAM = re.compile(f";([a-zA-Z0-9-]+)=({_PARAM_VALUES})")
_VALUE = re.compile(f"({_QSAFE}|{_SAFE})(,|$)")


def _install_fast_content_line_parser():
    from ics.grammar.parse import ContentLine

    if getattr(ContentLine.parse, "_fast", False):
        return
    original = ContentLine.parse.__func__

    def parse(cls, line, nr=-1):
        m = None if ("\n" in line or "\r" in line) else _CONTENT_LINE.fullmatch(line)
        if m is None:
            return original(cls, line, nr)
        params = {}
        for pm in _PARAM.finditer(m.group(2)):
            values = []
            for vm in _VALUE.finditer(pm.group(2)):
                v = vm.group(1)
                values.append(v[1:-1] if v.startswith('"') else v)
                if not vm.group(2):
                    break
            params[pm.group(1)] = values  # a repeated param name: last one wins, as in ics
        return cls(m.group(1), params, m.group(3))

    parse._fast = True
    ContentLine.parse = classmethod(parse)


# ics turns compact iCal dates ("20250127T090000") into Arrow objects with
# arrow.get(string, "YYYYMMDDTHHmmss"), which builds a new arrow parser and
# its regexes for every date: most of the remaining parse time. For plain
# ASCII-digit dates this computes the same Arrow (UTC, as arrow does for a
# format without timezone) directly. Anything else (dashes, hour 24, invalid
# dates, other digits) goes to the original, so results and errors match.
_COMPACT_DATE = re.compile(r"([0-9]{4})([0-9]{2})(?:([0-9]{2})(?:T([0-9]{2})(?:([0-9]{2})([0-9]{2})?)?)?)?")


def _install_fast_date_parser():
    import ics.utils
    from arrow import Arrow

    if getattr(ics.utils.arrow_get, "_fast", False):
        return
    original = ics.utils.arrow_get
    utc = dttz.tzutc()

    def arrow_get(string):
        if "/" not in string and "-" not in string:
            m = _COMPACT_DATE.fullmatch(string.rstrip("Z"))
            if m is not None:
                parts = [int(p) if p is not None else None for p in m.groups()]
                year, month, day, hour, minute, second = parts
                if hour is None or hour < 24:
                    try:
                        return Arrow(year, month, day or 1, hour or 0, minute or 0, second or 0, 0, utc)
                    except ValueError:
                        pass  # invalid date: let arrow raise its own error
        return original(string)

    arrow_get._fast = True
    ics.utils.arrow_get = arrow_get


def parse_ics(content):
    """``ics.Calendar`` of an .ics text, safe to call from several threads."""
    from ics import Calendar
    import ics.event
    with _ICS_LOCK:
        _install_fast_content_line_parser()
        _install_fast_date_parser()
        # ics makes up a random UID for a VEVENT without one, a new one on
        # every parse, so the cache would add the event again on every sync.
        # Mark it here (unique, as ics keeps events in a set hashed by UID);
        # _expand_calendar_events replaces it with a stable one.
        original_uid_gen = ics.event.uid_gen
        counter = itertools.count()
        ics.event.uid_gen = lambda: f"{NO_UID_MARKER}{next(counter)}"
        try:
            return Calendar(content)
        finally:
            ics.event.uid_gen = original_uid_gen


NO_UID_MARKER = "nouid-pending-"


def stable_uid(event):
    """UID for an event its feed serves without one: the same on every sync
    as long as its name, times and recurrence rule stay the same."""
    rrule = next((c.value for c in getattr(event, "extra", []) if c.name == "RRULE"), "")
    key = f"{event.name}|{event.begin}|{event.end}|{rrule}"
    return "nouid-" + hashlib.md5(key.encode()).hexdigest()


def expand_calendar_events(events, errors=None, **kwargs):
    with _ICS_LOCK:
        return _expand_calendar_events(events, errors, **kwargs)


def _expand_calendar_events(events, errors=None, **kwargs):
    """Expand all events of a calendar into ``(event, start, end, uid)``.

    Handles RECURRENCE-ID overrides: the override replaces the master
    series' occurrence for that date (and takes over its uid), and a
    cancelled override just removes it. Events that fail to parse are skipped
    and their exception appended to ``errors`` if given.
    """
    events = list(events)
    for event in events:
        if not event.uid or event.uid.startswith(NO_UID_MARKER):
            event.uid = stable_uid(event)
    overrides = {}
    keys = {}
    for event in events:
        try:
            keys[id(event)] = recurrence_id_key(event)
        except Exception:
            keys[id(event)] = None
        if keys[id(event)] and event.uid:
            overrides.setdefault(event.uid, set()).add(keys[id(event)])

    result = []
    for event in events:
        try:
            key = keys[id(event)]
            if key and event.uid:
                if (getattr(event, "status", None) or "").upper() == "CANCELLED":
                    continue
                for start, end, _ in expand_event_occurrences(event, **kwargs):
                    result.append((event, start, end, f"{event.uid}-{key}"))
            else:
                for start, end, uid in expand_event_occurrences(
                    event, overridden=overrides.get(event.uid), **kwargs
                ):
                    result.append((event, start, end, uid))
        except Exception as e:
            print(f"Skipping event: {e}")
            if errors is not None:
                errors.append(e)
    return result


def is_free_event(event):
    """True if the event is marked as free / available (TRANSP:TRANSPARENT)."""
    return bool(getattr(event, "transparent", False))


_OCCURRENCE_SUFFIX = re.compile(r"-\d{4}-\d{2}-\d{2}$")


def hash_url(url):
    return hashlib.md5(url.encode()).hexdigest()

def get_cache_file_path(url):
    return f"data/{hash_url(url)}.csv"

def decode_ics_response(response):
    """Text of a fetched .ics feed.

    iCalendar is UTF-8 by default (RFC 5545), but `requests` falls back to
    ISO-8859-1 for a text/* response without a charset, which turns "☕"
    into "â\\x98\\x95". Use the declared charset when there is one,
    otherwise UTF-8.
    """
    if "charset" in (response.headers.get("Content-Type") or "").lower():
        return response.text
    try:
        return response.content.decode("utf-8")
    except UnicodeDecodeError:
        return response.text


# Two-character sequences that only appear when UTF-8 was decoded as Latin-1:
# a UTF-8 lead byte (Ã/Â for 2-byte, â/ã/ä... for 3-byte, ð for 4-byte
# characters such as emojis) followed by a continuation byte (0x80-0xBF).
_MOJIBAKE = re.compile("[Â-ô][\u0080-¿]")


def repair_mojibake(text):
    """Undo UTF-8 text that was decoded as Latin-1 ("â\\x98\\x95 Coffee" ->
    "☕ Coffee"). Text that isn't garbled is returned unchanged."""
    if not isinstance(text, str) or not _MOJIBAKE.search(text):
        return text
    try:
        return text.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text


def load_cached_events(url):
    return read_events_csv(get_cache_file_path(url))


def read_events_csv(path):
    """Events of one CSV cache file (empty DataFrame if missing or empty)."""
    if os.path.exists(path) and os.path.getsize(path) > 0:
        try:
            # uid as text: all-numeric UIDs ("4711") would otherwise come back
            # as numbers and never match the feed's UIDs when merging.
            df = pd.read_csv(path, parse_dates=["start", "end"], dtype={"uid": str})
        except pd.errors.EmptyDataError:
            return pd.DataFrame()  # Recover gracefully if file is corrupt or empty
        # Older caches of feeds served without a charset hold garbled names;
        # repair them on read (they're written back fixed on the next sync).
        for col in ("event_name", "calendar"):
            if col in df and df[col].dtype == object:
                df[col] = df[col].map(repair_mojibake)
        return df
    return pd.DataFrame()

def save_events_to_cache(url, df):
    if df.empty or df.columns.empty:
        return  # Prevent saving if no usable data
    path = get_cache_file_path(url)
    df.to_csv(path, index=False)

_store_locks = {}
_store_locks_guard = threading.Lock()


def update_event_store(url, new_events_df, cutoff_days=30, additive=False):
    """`_update_event_store` with one writer per cache file at a time:
    calendars sync in parallel, and two of them (or a sync and the
    background refresh) may share a URL."""
    path = get_cache_file_path(url)
    with _store_locks_guard:
        lock = _store_locks.setdefault(path, threading.Lock())
    with lock:
        return _update_event_store(url, new_events_df, cutoff_days, additive)


def _update_event_store(url, new_events_df, cutoff_days=30, additive=False):
    """Merge new events into the cached event store for ``url``.

    Two modes:

    * Feed refresh (``additive=False``, default): the URL is authoritative for
      the recent window, so cached events newer than ``cutoff_days`` are dropped
      and replaced by whatever the feed currently contains. Events not present
      in the feed anymore are removed from the recent window.
    * Additive merge (``additive=True``, used by the manual ICS import): keep
      ALL existing cached events, replacing only those whose uid also appears in
      the new set. This never deletes the recent window, so importing a partial
      .ics file adds to the calendar instead of wiping unrelated events.
    """
    cached_df = load_cached_events(url)
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(cutoff_days)

    if "uid" in new_events_df.columns:
        if not cached_df.empty and "uid" in cached_df.columns:
            if additive:
                # Keep everything; only matching UIDs get replaced below.
                old_df = cached_df
            else:
                # Only keep old events that are outside the replacement range
                old_df = cached_df[cached_df["start"] < cutoff]
            # Replace events by dropping any matching UIDs
            uids_to_keep = set(new_events_df["uid"])
            # Rows cached under a series' bare uid (e.g. RECURRENCE-ID
            # overrides from older versions) are superseded by the series'
            # date-suffixed occurrence rows.
            uids_to_keep |= {
                _OCCURRENCE_SUFFIX.sub("", u) for u in uids_to_keep
                if isinstance(u, str) and _OCCURRENCE_SUFFIX.search(u)
            }
            old_df = old_df[~old_df["uid"].isin(uids_to_keep)]
        else:
            old_df = pd.DataFrame()

        combined_df = pd.concat([old_df, new_events_df], ignore_index=True)
    elif new_events_df.empty:
        # Feed returned no events (e.g. a transient empty response): keep
        # serving the cache instead of making the calendar disappear.
        return cached_df
    else:
        combined_df = new_events_df  # fallback

    save_events_to_cache(url, combined_df)
    return combined_df
