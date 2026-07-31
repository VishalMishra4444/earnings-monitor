"""Polling-cadence rules for how often `check` should actually do work.

Rules (all in America/New_York local time, DST-aware via zoneinfo):

- Weekdays, 6:00 a.m. through 11:45 p.m. ET: poll every 15 minutes.
- Weekdays outside that window: poll hourly.
- Weekends (any time): poll hourly.

The GitHub Actions cron trigger fires unconditionally on a tight schedule
(every 15 minutes); this module is what decides, on each invocation,
whether enough wall-clock time has actually passed to justify doing real
work, so the *business* cadence is correct even though the *trigger*
cadence is fixed. Using `zoneinfo` rather than a fixed UTC offset means
the 6:00 a.m.-11:45 p.m. window automatically stays correct across the
US daylight-saving-time transitions.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")

REPORTING_WINDOW_START = time(6, 0)
REPORTING_WINDOW_END = time(23, 45)

FREQUENT_INTERVAL = timedelta(minutes=15)
SPARSE_INTERVAL = timedelta(hours=1)

# Small allowance so a trigger firing a few seconds early/late (scheduler
# jitter, slow container start) doesn't get treated as "not due yet".
_DUE_TOLERANCE = timedelta(seconds=30)


def is_weekday(moment_et: datetime) -> bool:
    return moment_et.weekday() < 5  # Monday=0 ... Sunday=6


def is_within_reporting_window(moment_et: datetime) -> bool:
    return REPORTING_WINDOW_START <= moment_et.time() <= REPORTING_WINDOW_END


def required_interval(now_utc: datetime) -> timedelta:
    """The minimum time that must elapse between checks, given the current
    moment. Weekdays 6am-11:45pm ET get the frequent (15-minute) cadence;
    everything else (weekday nights/early mornings, and all of any
    weekend) gets the sparse (hourly) cadence."""
    now_et = now_utc.astimezone(EASTERN)
    if is_weekday(now_et) and is_within_reporting_window(now_et):
        return FREQUENT_INTERVAL
    return SPARSE_INTERVAL


def is_due(now_utc: datetime, last_check_at: Optional[datetime]) -> bool:
    """Whether a check should actually run now, given when the last one ran."""
    if last_check_at is None:
        return True
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    if last_check_at.tzinfo is None:
        last_check_at = last_check_at.replace(tzinfo=timezone.utc)
    elapsed = now_utc - last_check_at
    return elapsed + _DUE_TOLERANCE >= required_interval(now_utc)
