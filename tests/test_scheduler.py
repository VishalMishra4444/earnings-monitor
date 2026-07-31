from datetime import datetime, timedelta, timezone

from src.scheduler import is_due, required_interval


def test_weekday_reporting_hours_use_fifteen_minute_interval():
    # 2026-03-09 is a Monday; 14:00 UTC is 10:00 EDT (within 6am-11:45pm ET).
    now = datetime(2026, 3, 9, 14, 0, tzinfo=timezone.utc)
    assert required_interval(now) == timedelta(minutes=15)


def test_weekday_outside_reporting_hours_uses_hourly_interval():
    # 2026-03-09 04:00 UTC is midnight EST -- before the 6am ET window opens.
    now = datetime(2026, 3, 9, 4, 0, tzinfo=timezone.utc)
    assert required_interval(now) == timedelta(hours=1)


def test_weekend_uses_hourly_interval_even_during_daytime():
    # 2026-03-07 is a Saturday, 14:00 UTC = 9:00 EST daytime.
    now = datetime(2026, 3, 7, 14, 0, tzinfo=timezone.utc)
    assert required_interval(now) == timedelta(hours=1)


def test_dst_transition_keeps_reporting_window_correct_in_local_time():
    """The same UTC instant must map to different local times (and
    therefore different due-ness) across a daylight-saving transition,
    proving the reporting window is computed in America/New_York local
    time via zoneinfo rather than a fixed UTC offset."""
    # 10:30 UTC in EDT (after DST starts, UTC-4) is 6:30am ET -- inside window.
    during_edt = datetime(2026, 3, 9, 10, 30, tzinfo=timezone.utc)
    assert required_interval(during_edt) == timedelta(minutes=15)

    # The same wall-clock UTC time in EST (UTC-5) is 5:30am ET -- outside window.
    during_est = datetime(2026, 1, 9, 10, 30, tzinfo=timezone.utc)
    assert required_interval(during_est) == timedelta(hours=1)


def test_is_due_true_when_never_checked_before():
    now = datetime(2026, 3, 9, 14, 0, tzinfo=timezone.utc)
    assert is_due(now, None) is True


def test_is_due_false_within_frequent_interval():
    now = datetime(2026, 3, 9, 14, 0, tzinfo=timezone.utc)
    last_checked = now - timedelta(minutes=10)
    assert is_due(now, last_checked) is False


def test_is_due_true_after_frequent_interval_elapses():
    now = datetime(2026, 3, 9, 14, 0, tzinfo=timezone.utc)
    last_checked = now - timedelta(minutes=16)
    assert is_due(now, last_checked) is True


def test_is_due_false_within_sparse_interval_on_weekend():
    now = datetime(2026, 3, 7, 14, 0, tzinfo=timezone.utc)
    last_checked = now - timedelta(minutes=20)
    assert is_due(now, last_checked) is False


def test_is_due_true_after_sparse_interval_elapses_on_weekend():
    now = datetime(2026, 3, 7, 14, 0, tzinfo=timezone.utc)
    last_checked = now - timedelta(minutes=61)
    assert is_due(now, last_checked) is True


def test_is_due_handles_naive_datetimes_as_utc():
    now = datetime(2026, 3, 9, 14, 0)
    last_checked = now - timedelta(minutes=16)
    assert is_due(now, last_checked) is True
