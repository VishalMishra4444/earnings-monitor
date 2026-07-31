from datetime import datetime, timezone
from pathlib import Path

from src.models import EarningsEvent, EarningsEventStatus, Filing, FilingType
from src.state_manager import SqliteStateStore


def make_filing(url: str) -> Filing:
    return Filing(
        issuer_id="ACME",
        source="sec",
        filing_type=FilingType.FORM_10Q,
        title="Q1 results",
        url=url,
        filed_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
        accession_number="0001-26-000001",
    )


def test_has_seen_filing_false_before_record(tmp_path: Path):
    store = SqliteStateStore(tmp_path / "state.db")
    filing = make_filing("https://example.com/1")
    assert store.has_seen_filing(filing.dedupe_key()) is False
    store.close()


def test_record_filing_seen_marks_it_seen(tmp_path: Path):
    store = SqliteStateStore(tmp_path / "state.db")
    filing = make_filing("https://example.com/1")
    store.record_filing_seen(filing)
    assert store.has_seen_filing(filing.dedupe_key()) is True
    store.close()


def test_record_filing_seen_is_idempotent(tmp_path: Path):
    store = SqliteStateStore(tmp_path / "state.db")
    filing = make_filing("https://example.com/1")
    store.record_filing_seen(filing)
    store.record_filing_seen(filing)  # should not raise
    assert store.has_seen_filing(filing.dedupe_key()) is True
    store.close()


def test_upsert_and_get_event_round_trips(tmp_path: Path):
    store = SqliteStateStore(tmp_path / "state.db")
    event = EarningsEvent(issuer_id="ACME", fiscal_period_label="Q1 FY2026")
    store.upsert_event(event)

    fetched = store.get_event("ACME", "Q1 FY2026")
    assert fetched is not None
    assert fetched.issuer_id == "ACME"
    assert fetched.status == EarningsEventStatus.PENDING
    store.close()


def test_upsert_event_overwrites_existing(tmp_path: Path):
    store = SqliteStateStore(tmp_path / "state.db")
    event = EarningsEvent(issuer_id="ACME", fiscal_period_label="Q1 FY2026")
    store.upsert_event(event)

    event.status = EarningsEventStatus.REPORT_SENT
    store.upsert_event(event)

    fetched = store.get_event("ACME", "Q1 FY2026")
    assert fetched is not None
    assert fetched.status == EarningsEventStatus.REPORT_SENT
    store.close()


def test_get_event_returns_none_when_absent(tmp_path: Path):
    store = SqliteStateStore(tmp_path / "state.db")
    assert store.get_event("ACME", "Q1 FY2026") is None
    store.close()


def test_checkpoint_round_trip(tmp_path: Path):
    store = SqliteStateStore(tmp_path / "state.db")
    assert store.get_last_checked("ACME", "sec") is None

    store.set_last_checked("ACME", "sec", "2026-05-01T00:00:00+00:00")
    assert store.get_last_checked("ACME", "sec") == "2026-05-01T00:00:00+00:00"

    store.set_last_checked("ACME", "sec", "2026-05-02T00:00:00+00:00")
    assert store.get_last_checked("ACME", "sec") == "2026-05-02T00:00:00+00:00"
    store.close()
