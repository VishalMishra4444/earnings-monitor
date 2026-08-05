from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from src.scheduler import is_digest_due, is_due, latest_digest_slot, required_interval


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


# --- Digest scheduling (6am/6pm America/New_York) ---------------------------


def test_latest_digest_slot_is_todays_six_am_just_after_it():
    # 2026-03-09 is EDT (UTC-4): 10:01 UTC = 6:01am ET.
    now_et = datetime(2026, 3, 9, 10, 1, tzinfo=timezone.utc).astimezone(ZoneInfo("America/New_York"))
    slot = latest_digest_slot(now_et)
    assert (slot.hour, slot.minute) == (6, 0)
    assert slot.date() == now_et.date()


def test_latest_digest_slot_before_six_am_falls_back_to_previous_evening():
    now_et = datetime(2026, 3, 9, 5, 0, tzinfo=ZoneInfo("America/New_York"))
    slot = latest_digest_slot(now_et)
    assert (slot.hour, slot.minute) == (18, 0)
    assert slot.date() == (now_et.date() - timedelta(days=1))


def test_is_digest_due_true_when_never_sent_before():
    now = datetime(2026, 3, 9, 11, 0, tzinfo=timezone.utc)  # 6am+ ET
    assert is_digest_due(now, None) is True


def test_is_digest_due_false_after_slot_already_sent():
    now = datetime(2026, 3, 9, 11, 0, tzinfo=timezone.utc)  # 7am EDT, slot = 6am ET today
    last_digest_sent_at = datetime(2026, 3, 9, 10, 5, tzinfo=timezone.utc)  # just after 6am ET
    assert is_digest_due(now, last_digest_sent_at) is False


def test_is_digest_due_true_once_a_new_slot_is_reached():
    # Last digest was the 6am ET slot; now it's past the 6pm ET slot.
    last_digest_sent_at = datetime(2026, 3, 9, 10, 5, tzinfo=timezone.utc)  # ~6:05am ET
    now = datetime(2026, 3, 9, 22, 10, tzinfo=timezone.utc)  # ~6:10pm ET
    assert is_digest_due(now, last_digest_sent_at) is True


def test_is_digest_due_catches_up_after_a_missed_slot():
    # Last digest was sent two days ago; the most recent slot (whatever it
    # is) is still due, since nothing queued has been dropped in the meantime.
    last_digest_sent_at = datetime(2026, 3, 7, 10, 5, tzinfo=timezone.utc)
    now = datetime(2026, 3, 9, 11, 0, tzinfo=timezone.utc)
    assert is_digest_due(now, last_digest_sent_at) is True
