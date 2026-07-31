from datetime import datetime, timezone
from typing import Optional

from src.models import EarningsEvent, EarningsEventStatus, Filing, FilingType
from src.period_matcher import group_filings_into_events, merge_into_state


class FakeStateStore:
    """Minimal in-memory double satisfying the subset of StateStore used by
    period_matcher, so these tests stay deterministic and offline."""

    def __init__(self) -> None:
        self._events: dict[tuple[str, str], EarningsEvent] = {}

    def get_event(self, issuer_id: str, fiscal_period_label: str) -> Optional[EarningsEvent]:
        return self._events.get((issuer_id, fiscal_period_label))

    def upsert_event(self, event: EarningsEvent) -> None:
        self._events[(event.issuer_id, event.fiscal_period_label)] = event


def make_filing(title: str, url: str, filed_at: datetime, filing_type: FilingType = FilingType.PRESS_RELEASE) -> Filing:
    return Filing(
        issuer_id="ACME",
        source="sec",
        filing_type=filing_type,
        title=title,
        url=url,
        filed_at=filed_at,
    )


def test_group_filings_into_events_groups_by_extracted_period():
    filed_at = datetime(2026, 5, 1, tzinfo=timezone.utc)
    filings = [
        make_filing("Company Reports First Quarter 2026 Results", "https://example.com/1", filed_at),
        make_filing("Q1 FY2026 Earnings Call Transcript", "https://example.com/2", filed_at, FilingType.TRANSCRIPT),
        make_filing("Company Reports Second Quarter 2026 Results", "https://example.com/3", filed_at),
    ]

    events = group_filings_into_events("ACME", filings)

    assert len(events) == 2
    by_period = {e.fiscal_period_label: e for e in events}
    assert len(by_period["Q1 FY2026"].filings) == 2
    assert len(by_period["Q2 FY2026"].filings) == 1


def test_group_filings_without_period_falls_back_to_filed_date():
    filed_at = datetime(2026, 5, 1, tzinfo=timezone.utc)
    filings = [make_filing("Notice of meeting", "https://example.com/1", filed_at)]

    events = group_filings_into_events("ACME", filings)

    assert len(events) == 1
    assert events[0].fiscal_period_label == "UNDATED-2026-05-01"


def test_merge_into_state_creates_new_event_when_absent():
    store = FakeStateStore()
    filed_at = datetime(2026, 5, 1, tzinfo=timezone.utc)
    events = group_filings_into_events("ACME", [make_filing("Q1 2026 Results", "https://example.com/1", filed_at)])

    changed = merge_into_state(store, events)

    assert len(changed) == 1
    assert store.get_event("ACME", "Q1 FY2026") is not None


def test_merge_into_state_appends_new_filings_to_existing_event():
    store = FakeStateStore()
    filed_at = datetime(2026, 5, 1, tzinfo=timezone.utc)
    first_batch = group_filings_into_events("ACME", [make_filing("Q1 2026 Results", "https://example.com/1", filed_at)])
    merge_into_state(store, first_batch)

    second_batch = group_filings_into_events(
        "ACME",
        [
            make_filing("Q1 2026 Results", "https://example.com/1", filed_at),  # duplicate, should not re-add
            make_filing("Q1 FY2026 Transcript", "https://example.com/2", filed_at, FilingType.TRANSCRIPT),
        ],
    )
    changed = merge_into_state(store, second_batch)

    assert len(changed) == 1
    merged_event = store.get_event("ACME", "Q1 FY2026")
    assert merged_event is not None
    assert len(merged_event.filings) == 2


def test_merge_into_state_skips_events_with_no_new_filings():
    store = FakeStateStore()
    filed_at = datetime(2026, 5, 1, tzinfo=timezone.utc)
    filing = make_filing("Q1 2026 Results", "https://example.com/1", filed_at)
    first_batch = group_filings_into_events("ACME", [filing])
    merge_into_state(store, first_batch)

    second_batch = group_filings_into_events("ACME", [filing])
    changed = merge_into_state(store, second_batch)

    assert changed == []


def test_merge_into_state_does_not_reopen_already_sent_event_status():
    store = FakeStateStore()
    filed_at = datetime(2026, 5, 1, tzinfo=timezone.utc)
    filing = make_filing("Q1 2026 Results", "https://example.com/1", filed_at)
    first_batch = group_filings_into_events("ACME", [filing])
    merge_into_state(store, first_batch)

    sent_event = store.get_event("ACME", "Q1 FY2026")
    assert sent_event is not None
    sent_event.status = EarningsEventStatus.REPORT_SENT
    store.upsert_event(sent_event)

    new_filing = make_filing("Q1 FY2026 Transcript", "https://example.com/2", filed_at, FilingType.TRANSCRIPT)
    changed = merge_into_state(store, group_filings_into_events("ACME", [new_filing]))

    assert len(changed) == 1
    assert changed[0].status == EarningsEventStatus.REPORT_SENT
