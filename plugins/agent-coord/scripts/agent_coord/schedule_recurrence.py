"""Validated interval and local-calendar recurrence without external dependencies.

A recurrence may restrict delivery to selected days of the week
(``days_of_week``, lowercase English day names) and, for interval schedules,
to a daily local active window (``active_hours`` with ``start`` and ``end`` in
24-hour ``HH:MM``). The window is half-open: ``08:00``–``18:00`` admits 08:00
and excludes 18:00. A window whose end precedes its start crosses midnight and
belongs to the day on which it opens. All wall times use the schedule's IANA
time zone, so windows follow daylight-saving changes.
"""
from __future__ import annotations

import calendar
from datetime import datetime, time, timedelta
import math
import re
from zoneinfo import ZoneInfo

from .store import CoordinationError

DAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
CALENDAR_FREQUENCIES = {"daily", "weekdays", "weekly", "monthly"}
WALL_TIME = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")
# Bounds the search for an in-window interval occurrence. Each step advances
# to the next window opening, so this covers years of selected-day windows.
WINDOW_SEARCH_STEPS = 5000
WINDOW_SEARCH_SECONDS = 10 * 366 * 86400


def validate_recurrence(value):
    if value is None:
        return None
    if not isinstance(value, dict) or not isinstance(value.get("frequency"), str):
        raise CoordinationError("Choose a valid repeat schedule.")
    frequency = value["frequency"]
    window = {"days_of_week", "active_hours"}
    if frequency == "interval":
        required, optional = {"frequency", "minutes"}, window
        if set(value) - required - window or type(value.get("minutes")) is not int or not 1 <= value["minutes"] <= 525600:
            raise CoordinationError("Repeat intervals must be between 1 and 525600 whole minutes.")
    elif frequency in CALENDAR_FREQUENCIES:
        required, optional = {"frequency"}, {"days_of_week"} if frequency == "daily" else set()
        if set(value) - required - window:
            raise CoordinationError("Choose a valid repeat schedule.")
    else:
        raise CoordinationError("Choose a valid repeat schedule.")
    if set(value) - required - optional:
        raise CoordinationError("Selected days apply to daily and interval schedules; active hours apply to interval schedules.")
    result = {key: value[key] for key in required}
    if "days_of_week" in value:
        days = value["days_of_week"]
        if (not isinstance(days, list) or not days or any(not isinstance(day, str) or day not in DAY_NAMES for day in days)
                or len(set(days)) != len(days)):
            raise CoordinationError("days_of_week must list distinct day names: " + ", ".join(DAY_NAMES) + ".")
        # Canonical Monday-first order keeps saved requests comparable.
        result["days_of_week"] = [day for day in DAY_NAMES if day in days]
    if "active_hours" in value:
        hours = value["active_hours"]
        if (not isinstance(hours, dict) or set(hours) != {"start", "end"}
                or any(not isinstance(hours[key], str) or not WALL_TIME.fullmatch(hours[key]) for key in ("start", "end"))):
            raise CoordinationError("active_hours must contain start and end times in 24-hour HH:MM form.")
        if hours["start"] == hours["end"]:
            raise CoordinationError("Active hours need different start and end times. Omit active_hours to run all day.")
        result["active_hours"] = {"start": hours["start"], "end": hours["end"]}
    return result


def has_window(recurrence):
    return bool(recurrence) and ("days_of_week" in recurrence or "active_hours" in recurrence)


def _selected_days(recurrence):
    return {DAY_NAMES.index(day) for day in recurrence.get("days_of_week", DAY_NAMES)}


def _minutes(text):
    hour, minute = text.split(":")
    return int(hour) * 60 + int(minute)


def within_window(recurrence, timezone, timestamp):
    """Return whether a delivery at ``timestamp`` satisfies the recurrence window."""
    if not has_window(recurrence):
        return True
    local = datetime.fromtimestamp(timestamp, ZoneInfo(timezone))
    days = _selected_days(recurrence)
    hours = recurrence.get("active_hours")
    if hours is None:
        return local.weekday() in days
    start, end = _minutes(hours["start"]), _minutes(hours["end"])
    minute = local.hour * 60 + local.minute
    if start < end:
        return start <= minute < end and local.weekday() in days
    if minute >= start:
        return local.weekday() in days
    # The early-morning part of an overnight window opened the previous day.
    return minute < end and (local.weekday() - 1) % 7 in days


def _transition(zone, low, high):
    """Return the first whole second in ``(low, high]`` whose UTC offset equals ``high``'s."""
    target = datetime.fromtimestamp(high, zone).utcoffset()
    low, high = math.floor(low), math.ceil(high)
    while high - low > 1:
        middle = (low + high) // 2
        if datetime.fromtimestamp(middle, zone).utcoffset() == target:
            high = middle
        else:
            low = middle
    return float(high)


def _openings(day, opening, zone):
    """Return instants on a local day where window membership can begin.

    These are every instance of the opening wall time (both instances of a
    repeated autumn time) and any UTC-offset change during the day: the end of
    a spring gap that contains the opening, or an autumn change that moves the
    wall clock back into the window.
    """
    naive = datetime.combine(day, opening)
    instants = {naive.replace(tzinfo=zone, fold=fold).timestamp() for fold in (0, 1)}
    midnight = datetime.combine(day, time(0, 0)).replace(tzinfo=zone).timestamp()
    following = datetime.combine(day + timedelta(days=1), time(0, 0)).replace(tzinfo=zone).timestamp()
    if datetime.fromtimestamp(midnight, zone).utcoffset() != datetime.fromtimestamp(following, zone).utcoffset():
        instants.add(_transition(zone, midnight, following))
    return instants


def _next_opening(recurrence, timezone, timestamp):
    """Return the first instant at or after ``timestamp`` inside the window."""
    if within_window(recurrence, timezone, timestamp):
        return timestamp
    zone = ZoneInfo(timezone)
    local = datetime.fromtimestamp(timestamp, zone)
    hours = recurrence.get("active_hours")
    opening = time.fromisoformat(hours["start"]) if hours else time(0, 0)
    # Two weeks plus a day covers a weekly window lost to one spring gap.
    for offset in range(16):
        candidates = [instant for instant in _openings(local.date() + timedelta(days=offset), opening, zone)
                      if instant >= timestamp and within_window(recurrence, timezone, instant)]
        if candidates:
            return min(candidates)
    raise CoordinationError("No upcoming occurrence could be calculated. Review this schedule.")


def next_occurrence(anchor, after, timezone, recurrence):
    """Return the first occurrence strictly after ``after``, preserving the anchor.

    Calendar schedules retain local wall time. Nonexistent DST times are skipped;
    ambiguous times run once. Monthly schedules use the last day of short months.
    Interval schedules retain elapsed time, including across DST transitions,
    and skip occurrences outside their selected days and active hours.
    """
    if recurrence["frequency"] == "interval":
        seconds = recurrence["minutes"] * 60
        candidate = anchor + max(0, math.floor((after - anchor) / seconds) + 1) * seconds
        if not has_window(recurrence):
            return candidate
        for _ in range(WINDOW_SEARCH_STEPS):
            if candidate - after > WINDOW_SEARCH_SECONDS:
                break
            if within_window(recurrence, timezone, candidate):
                return candidate
            opening = _next_opening(recurrence, timezone, candidate)
            candidate = anchor + math.ceil((opening - anchor) / seconds) * seconds
        raise CoordinationError("No upcoming occurrence could be calculated. Review this schedule.")
    zone = ZoneInfo(timezone)
    start = datetime.fromtimestamp(anchor, zone)
    current = datetime.fromtimestamp(max(anchor, after), zone)
    frequency = recurrence["frequency"]
    days = _selected_days(recurrence)
    if frequency == "monthly":
        month = max(0, (current.year - start.year) * 12 + current.month - start.month)
    else:
        day = max(0, (current.date() - start.date()).days)
        if frequency == "weekly":
            day -= day % 7
    # Starting near 'after' bounds work even after years of downtime.
    for _ in range(370):
        if frequency == "monthly":
            year, month_index = divmod(start.year * 12 + start.month - 1 + month, 12)
            candidate = start.replace(year=year, month=month_index + 1,
                                      day=min(start.day, calendar.monthrange(year, month_index + 1)[1]))
            month += 1
        else:
            candidate = start + timedelta(days=day)
            day += 7 if frequency == "weekly" else 1
            if frequency == "weekdays" and candidate.weekday() >= 5:
                continue
            if candidate.weekday() not in days:
                continue
        timestamp = candidate.timestamp()
        # A UTC round trip distinguishes a real wall time from a spring gap.
        restored = datetime.fromtimestamp(timestamp, zone)
        if timestamp > after and restored.replace(tzinfo=None) == candidate.replace(tzinfo=None):
            return timestamp
    raise CoordinationError("No upcoming occurrence could be calculated. Review this schedule.")
