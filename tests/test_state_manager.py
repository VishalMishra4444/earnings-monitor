import hashlib
from datetime import date, datetime, timezone
from pathlib import Path

from src.models import DeliveryStatus, EarningsEvent, EarningsEventStatus, Filing, FilingType
from src.state_manager import SqliteStateStore


def make_filing(url: str, accession: str = "0001-26-000001") -> Filing:
    return Filing(
        issuer_id="ACME",
        source="sec",
        filing_type=FilingType.FORM_10Q,
        title="Q1 results",
        url=url,
        filed_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
        accession_number=accession,
    )


def make_event(**overrides) -> EarningsEvent:
    defaults = dict(
        issuer_id="ACME",
        period_end_date=date(2026, 3, 31),
        fiscal_year=2026,
        fiscal_quarter=1,
        fiscal_period_label="Q1 FY2026",
    )
    defaults.update(overrides)
    return EarningsEvent(**defaults)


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


def test_get_filing_by_accession_returns_stored_filing(tmp_path: Path):
    store = SqliteStateStore(tmp_path / "state.db")
    filing = make_filing("https://example.com/1", accession="0001-26-000099")
    store.record_filing_seen(filing)

    fetched = store.get_filing_by_accession("0001-26-000099")

    assert fetched is not None
    assert fetched.url == "https://example.com/1"
    store.close()


def test_get_filing_by_accession_returns_none_when_absent(tmp_path: Path):
    store = SqliteStateStore(tmp_path / "state.db")
    assert store.get_filing_by_accession("does-not-exist") is None
    store.close()


def test_content_hash_dedup_round_trip(tmp_path: Path):
    store = SqliteStateStore(tmp_path / "state.db")
    digest = hashlib.sha256(b"identical content").hexdigest()

    assert store.has_seen_content_hash(digest) is False
    store.record_content_hash(digest, "ACME", "https://example.com/v1")
    assert store.has_seen_content_hash(digest) is True
    store.close()


def test_upsert_and_get_event_round_trips(tmp_path: Path):
    store = SqliteStateStore(tmp_path / "state.db")
    event = make_event()
    store.upsert_event(event)

    fetched = store.get_event("ACME", "2026-03-31")
    assert fetched is not None
    assert fetched.issuer_id == "ACME"
    assert fetched.status == EarningsEventStatus.DETECTED
    store.close()


def test_get_event_by_key_parses_composite_key(tmp_path: Path):
    store = SqliteStateStore(tmp_path / "state.db")
    store.upsert_event(make_event())

    fetched = store.get_event_by_key("ACME:2026-03-31")

    assert fetched is not None
    assert fetched.period_end_date == date(2026, 3, 31)
    store.close()


def test_upsert_event_overwrites_existing(tmp_path: Path):
    store = SqliteStateStore(tmp_path / "state.db")
    event = make_event()
    store.upsert_event(event)

    event.status = EarningsEventStatus.FULL_REPORT_SENT
    store.upsert_event(event)

    fetched = store.get_event("ACME", "2026-03-31")
    assert fetched is not None
    assert fetched.status == EarningsEventStatus.FULL_REPORT_SENT
    store.close()


def test_get_event_returns_none_when_absent(tmp_path: Path):
    store = SqliteStateStore(tmp_path / "state.db")
    assert store.get_event("ACME", "2026-03-31") is None
    store.close()


def test_list_events_by_status_filters_correctly(tmp_path: Path):
    store = SqliteStateStore(tmp_path / "state.db")
    detected = make_event(period_end_date=date(2026, 3, 31), status=EarningsEventStatus.DETECTED)
    sent = make_event(period_end_date=date(2025, 12, 31), fiscal_quarter=4, fiscal_period_label="Q4 FY2025", status=EarningsEventStatus.FULL_REPORT_SENT)
    store.upsert_event(detected)
    store.upsert_event(sent)

    pending = store.list_events_by_status([EarningsEventStatus.DETECTED])

    assert len(pending) == 1
    assert pending[0].period_end_date == date(2026, 3, 31)
    store.close()


def test_list_all_events_returns_everything(tmp_path: Path):
    store = SqliteStateStore(tmp_path / "state.db")
    store.upsert_event(make_event(period_end_date=date(2026, 3, 31)))
    store.upsert_event(make_event(period_end_date=date(2025, 12, 31), fiscal_quarter=4, fiscal_period_label="Q4 FY2025"))

    assert len(store.list_all_events()) == 2
    store.close()


def test_list_events_by_delivery_status_filters_correctly(tmp_path: Path):
    store = SqliteStateStore(tmp_path / "state.db")
    ready = make_event(
        period_end_date=date(2026, 3, 31), delivery_status=DeliveryStatus.READY_FOR_DIGEST
    )
    delivered = make_event(
        period_end_date=date(2025, 12, 31), fiscal_quarter=4, fiscal_period_label="Q4 FY2025",
        delivery_status=DeliveryStatus.DELIVERED,
    )
    store.upsert_event(ready)
    store.upsert_event(delivered)

    pending = store.list_events_by_delivery_status([DeliveryStatus.READY_FOR_DIGEST])

    assert len(pending) == 1
    assert pending[0].period_end_date == date(2026, 3, 31)
    store.close()


def test_list_events_by_delivery_status_accepts_multiple_statuses(tmp_path: Path):
    store = SqliteStateStore(tmp_path / "state.db")
    ready = make_event(period_end_date=date(2026, 3, 31), delivery_status=DeliveryStatus.READY_FOR_DIGEST)
    corrected = make_event(
        period_end_date=date(2025, 12, 31), fiscal_quarter=4, fiscal_period_label="Q4 FY2025",
        delivery_status=DeliveryStatus.CORRECTED,
    )
    delivered = make_event(
        period_end_date=date(2025, 9, 30), fiscal_quarter=3, fiscal_period_label="Q3 FY2025",
        delivery_status=DeliveryStatus.DELIVERED,
    )
    for event in (ready, corrected, delivered):
        store.upsert_event(event)

    pending = store.list_events_by_delivery_status([DeliveryStatus.READY_FOR_DIGEST, DeliveryStatus.CORRECTED])

    assert {e.period_end_date for e in pending} == {date(2026, 3, 31), date(2025, 12, 31)}
    store.close()


def test_upsert_event_persists_delivery_status_change(tmp_path: Path):
    store = SqliteStateStore(tmp_path / "state.db")
    event = make_event()
    store.upsert_event(event)

    event.delivery_status = DeliveryStatus.DELIVERED
    event.digest_id = "2026-08-05T06:00:00-04:00"
    store.upsert_event(event)

    fetched = store.get_event("ACME", "2026-03-31")
    assert fetched is not None
    assert fetched.delivery_status == DeliveryStatus.DELIVERED
    assert fetched.digest_id == "2026-08-05T06:00:00-04:00"
    store.close()


def test_record_and_list_digest_history(tmp_path: Path):
    store = SqliteStateStore(tmp_path / "state.db")
    assert store.list_digest_history() == []

    store.record_digest("2026-08-05T06:00:00-04:00", "2026-08-05T06:00:05-04:00", 3, "SENT")
    store.record_digest("2026-08-05T18:00:00-04:00", "2026-08-05T18:00:03-04:00", 0, "NO_UPDATES")

    history = store.list_digest_history()
    assert [row[0] for row in history] == ["2026-08-05T06:00:00-04:00", "2026-08-05T18:00:00-04:00"]
    assert [row[2] for row in history] == [3, 0]
    assert [row[3] for row in history] == ["SENT", "NO_UPDATES"]
    store.close()


def test_checkpoint_round_trip(tmp_path: Path):
    store = SqliteStateStore(tmp_path / "state.db")
    assert store.get_last_checked("ACME", "sec") is None

    store.set_last_checked("ACME", "sec", "2026-05-01T00:00:00+00:00")
    assert store.get_last_checked("ACME", "sec") == "2026-05-01T00:00:00+00:00"

    store.set_last_checked("ACME", "sec", "2026-05-02T00:00:00+00:00")
    assert store.get_last_checked("ACME", "sec") == "2026-05-02T00:00:00+00:00"
    store.close()
