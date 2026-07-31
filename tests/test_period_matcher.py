from datetime import date, datetime, timezone
from typing import Optional

from src.models import (
    ActiveStatus,
    EarningsEvent,
    EarningsEventStatus,
    Filing,
    FilingType,
    Issuer,
    IssuerType,
    SecurityType,
)
from src.period_matcher import (
    compute_fiscal_label,
    derive_period_fields,
    derive_pregeneration_status,
    filings_differ_materially,
    find_amended_filing,
    fiscal_quarter_for_period_end,
    fiscal_year_end_date,
    fiscal_year_for_period_end,
    group_filings_into_events,
    merge_into_state,
    quarter_end_date,
)


class FakeStateStore:
    """Minimal in-memory double satisfying the subset of StateStore used by
    period_matcher, so these tests stay deterministic and offline."""

    def __init__(self) -> None:
        self._events: dict[tuple[str, str], EarningsEvent] = {}

    def get_event(self, issuer_id: str, period_end_date_iso: str) -> Optional[EarningsEvent]:
        return self._events.get((issuer_id, period_end_date_iso))

    def upsert_event(self, event: EarningsEvent) -> None:
        self._events[(event.issuer_id, event.period_end_date.isoformat())] = event


def make_issuer(**overrides) -> Issuer:
    defaults = dict(
        canonical_issuer_id="ACME",
        legal_name="Acme, Inc.",
        primary_ticker="ACME",
        exchange="Nasdaq",
        country_of_incorporation="United States (Delaware)",
        reporting_jurisdiction="US / SEC",
        issuer_type=IssuerType.DOMESTIC,
        active_status=ActiveStatus.ACTIVE,
        security_type=SecurityType.COMMON_STOCK,
        ir_url=None,
    )
    defaults.update(overrides)
    return Issuer(**defaults)


def make_filing(**overrides) -> Filing:
    defaults = dict(
        issuer_id="ACME",
        source="sec",
        filing_type=FilingType.FORM_8K,
        title="Results announcement",
        url="https://example.com/1",
        filed_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
        is_earnings_related=True,
    )
    defaults.update(overrides)
    return Filing(**defaults)


# --- Fiscal date math --------------------------------------------------------


def test_fiscal_year_for_period_end_calendar_year():
    assert fiscal_year_for_period_end(date(2026, 3, 31), fiscal_year_end_month=12) == 2026
    assert fiscal_year_for_period_end(date(2026, 12, 31), fiscal_year_end_month=12) == 2026


def test_fiscal_year_for_period_end_non_calendar_year():
    # Pro-Dex style June 30 fiscal year end: a September period end belongs
    # to the FY that ends the *following* June.
    assert fiscal_year_for_period_end(date(2025, 9, 30), fiscal_year_end_month=6) == 2026
    # A period ending in the same month as the FYE belongs to that FY.
    assert fiscal_year_for_period_end(date(2026, 6, 30), fiscal_year_end_month=6) == 2026


def test_fiscal_quarter_for_period_end_calendar_year():
    assert fiscal_quarter_for_period_end(date(2026, 3, 31), 12) == 1
    assert fiscal_quarter_for_period_end(date(2026, 6, 30), 12) == 2
    assert fiscal_quarter_for_period_end(date(2026, 9, 30), 12) == 3
    assert fiscal_quarter_for_period_end(date(2026, 12, 31), 12) == 4


def test_fiscal_quarter_for_period_end_non_calendar_year():
    # June 30 FYE issuer (e.g. Pro-Dex): Sept 30 is Q1, March 31 is Q3.
    assert fiscal_quarter_for_period_end(date(2025, 9, 30), 6) == 1
    assert fiscal_quarter_for_period_end(date(2026, 3, 31), 6) == 3
    assert fiscal_quarter_for_period_end(date(2026, 6, 30), 6) == 4


def test_quarter_end_date_round_trips_with_fiscal_quarter_for_period_end():
    for fye_month in (12, 6, 8, 2):
        for quarter in (1, 2, 3, 4):
            d = quarter_end_date(2026, fye_month, quarter)
            assert fiscal_quarter_for_period_end(d, fye_month) == quarter
            assert fiscal_year_for_period_end(d, fye_month) == 2026


def test_fiscal_year_end_date_handles_leap_year_february():
    assert fiscal_year_end_date(2028, 2) == date(2028, 2, 29)  # leap year
    assert fiscal_year_end_date(2026, 2) == date(2026, 2, 28)  # non-leap year


def test_compute_fiscal_label_quarterly_and_annual():
    assert compute_fiscal_label(2026, 1) == "Q1 FY2026"
    assert compute_fiscal_label(2026, None) == "FY2026"


# --- derive_period_fields ----------------------------------------------------


def test_derive_period_fields_uses_authoritative_period_end_when_present():
    issuer = make_issuer(fiscal_year_end_month=12)
    filing = make_filing(filing_type=FilingType.FORM_10Q, fiscal_period_end=date(2026, 9, 30))
    derive_period_fields(filing, issuer)
    assert filing.fiscal_quarter == 3
    assert filing.fiscal_year == 2026
    assert filing.fiscal_period_label == "Q3 FY2026"


def test_derive_period_fields_non_calendar_fiscal_year_from_sec_report_date():
    # Pro-Dex-style issuer, FYE June 30. A 10-Q with reportDate 2025-09-30
    # (SEC's authoritative period-of-report) must be labeled Q1 FY2026.
    issuer = make_issuer(fiscal_year_end_month=6)
    filing = make_filing(filing_type=FilingType.FORM_10Q, fiscal_period_end=date(2025, 9, 30))
    derive_period_fields(filing, issuer)
    assert filing.fiscal_quarter == 1
    assert filing.fiscal_year == 2026
    assert filing.fiscal_period_label == "Q1 FY2026"


def test_derive_period_fields_annual_form_has_no_quarter():
    issuer = make_issuer(fiscal_year_end_month=6)
    filing = make_filing(filing_type=FilingType.FORM_10K, fiscal_period_end=date(2026, 6, 30))
    derive_period_fields(filing, issuer)
    assert filing.fiscal_quarter is None
    assert filing.fiscal_period_label == "FY2026"


def test_derive_period_fields_falls_back_to_title_extraction_for_non_sec_source():
    issuer = make_issuer(fiscal_year_end_month=6)
    filing = make_filing(
        source="ir_page",
        filing_type=FilingType.PRESS_RELEASE,
        title="Acme Reports First Quarter Fiscal 2026 Results",
        fiscal_period_end=None,
    )
    derive_period_fields(filing, issuer)
    # Q1 of a June-FYE FY2026 ends September 30, 2025.
    assert filing.fiscal_period_end == date(2025, 9, 30)
    assert filing.fiscal_quarter == 1
    assert filing.fiscal_year == 2026


# --- group_filings_into_events -----------------------------------------------


def test_simultaneous_eight_k_and_ten_q_merge_into_one_event():
    issuer = make_issuer()
    same_period = date(2026, 3, 31)
    filed_same_day = datetime(2026, 5, 1, tzinfo=timezone.utc)
    filings = [
        make_filing(
            filing_type=FilingType.FORM_8K, title="Results of Operations", url="https://example.com/8k",
            fiscal_period_end=same_period, filed_at=filed_same_day,
        ),
        make_filing(
            filing_type=FilingType.FORM_10Q, title="Form 10-Q", url="https://example.com/10q",
            fiscal_period_end=same_period, filed_at=filed_same_day,
        ),
    ]

    events = group_filings_into_events(issuer, filings)

    assert len(events) == 1
    assert len(events[0].filings) == 2
    assert events[0].period_end_date == same_period


def test_same_day_filings_with_different_periods_do_not_merge():
    """Two filings filed on the same date must NOT be assumed to relate to
    the same quarter -- only a shared period_end_date should merge them."""
    issuer = make_issuer()
    filed_same_day = datetime(2026, 5, 1, tzinfo=timezone.utc)
    filings = [
        make_filing(
            filing_type=FilingType.FORM_8K, url="https://example.com/a",
            fiscal_period_end=date(2026, 3, 31), filed_at=filed_same_day,
        ),
        make_filing(
            filing_type=FilingType.FORM_8K, url="https://example.com/b",
            fiscal_period_end=date(2025, 12, 31), filed_at=filed_same_day,
        ),
    ]

    events = group_filings_into_events(issuer, filings)

    assert len(events) == 2
    assert {e.period_end_date for e in events} == {date(2026, 3, 31), date(2025, 12, 31)}


def test_filing_with_undeterminable_period_gets_its_own_event():
    issuer = make_issuer()
    filings = [
        make_filing(url="https://example.com/a", title="Notice of change", fiscal_period_end=None),
        make_filing(url="https://example.com/b", title="Another unrelated notice", fiscal_period_end=None),
    ]
    events = group_filings_into_events(issuer, filings)
    assert len(events) == 2  # never bucketed together just because they're both undated


# --- Amendment detection & materiality --------------------------------------


def test_find_amended_filing_matches_same_type_original():
    original = make_filing(filing_type=FilingType.FORM_10Q, url="https://example.com/orig", filing_form="10-Q")
    amendment = make_filing(filing_type=FilingType.FORM_10Q, url="https://example.com/amend", filing_form="10-Q/A")
    event = EarningsEvent(
        issuer_id="ACME", period_end_date=date(2026, 3, 31), fiscal_year=2026, fiscal_period_label="Q1 FY2026",
        filings=[original],
    )
    found = find_amended_filing(event, amendment)
    assert found is original


def test_find_amended_filing_returns_none_for_non_amendment():
    original = make_filing(filing_type=FilingType.FORM_10Q, url="https://example.com/orig", filing_form="10-Q")
    not_an_amendment = make_filing(filing_type=FilingType.FORM_10Q, url="https://example.com/other", filing_form="10-Q")
    event = EarningsEvent(
        issuer_id="ACME", period_end_date=date(2026, 3, 31), fiscal_year=2026, fiscal_period_label="Q1 FY2026",
        filings=[original],
    )
    assert find_amended_filing(event, not_an_amendment) is None


def test_filings_differ_materially_true_when_numbers_change():
    original_text = "Revenue was $10,432,000 for the quarter."
    amended_text = "Revenue was $11,000,000 for the quarter."
    assert filings_differ_materially(original_text, amended_text) is True


def test_filings_differ_materially_false_for_typo_only_correction():
    original_text = "Revenue was $10,432,000 for the quater."
    amended_text = "Revenue was $10,432,000 for the quarter."
    assert filings_differ_materially(original_text, amended_text) is False


# --- merge_into_state ---------------------------------------------------


def test_merge_into_state_creates_new_event_when_absent():
    store = FakeStateStore()
    issuer = make_issuer()
    events = group_filings_into_events(issuer, [make_filing(fiscal_period_end=date(2026, 3, 31))])

    changed = merge_into_state(store, issuer, events)

    assert len(changed) == 1
    assert store.get_event("ACME", "2026-03-31") is not None
    assert changed[0].status == EarningsEventStatus.DETECTED


def test_merge_into_state_appends_new_filings_to_existing_event():
    store = FakeStateStore()
    issuer = make_issuer()
    period = date(2026, 3, 31)
    first = group_filings_into_events(issuer, [make_filing(url="https://example.com/1", fiscal_period_end=period)])
    merge_into_state(store, issuer, first)

    second = group_filings_into_events(
        issuer,
        [
            make_filing(url="https://example.com/1", fiscal_period_end=period),  # duplicate, should not re-add
            make_filing(url="https://example.com/2", filing_type=FilingType.FORM_10Q, fiscal_period_end=period),
        ],
    )
    changed = merge_into_state(store, issuer, second)

    assert len(changed) == 1
    merged_event = store.get_event("ACME", "2026-03-31")
    assert len(merged_event.filings) == 2


def test_merge_into_state_skips_events_with_no_new_filings():
    store = FakeStateStore()
    issuer = make_issuer()
    filing = make_filing(fiscal_period_end=date(2026, 3, 31))
    merge_into_state(store, issuer, group_filings_into_events(issuer, [filing]))

    changed = merge_into_state(store, issuer, group_filings_into_events(issuer, [filing]))

    assert changed == []


# --- derive_pregeneration_status ---------------------------------------


def test_derive_status_flash_ready_when_earnings_release_present():
    event = EarningsEvent(
        issuer_id="ACME", period_end_date=date(2026, 3, 31), fiscal_year=2026, fiscal_period_label="Q1 FY2026",
        filings=[make_filing(filing_type=FilingType.FORM_8K, is_earnings_related=True)],
        status=EarningsEventStatus.DETECTED,
    )
    assert derive_pregeneration_status(event, make_issuer(), is_new=True) == EarningsEventStatus.FLASH_READY


def test_derive_status_filing_complete_when_no_transcript_expected():
    issuer = make_issuer(ir_url=None)
    event = EarningsEvent(
        issuer_id="ACME", period_end_date=date(2026, 3, 31), fiscal_year=2026, fiscal_period_label="Q1 FY2026",
        filings=[make_filing(filing_type=FilingType.FORM_10Q)],
        status=EarningsEventStatus.FLASH_READY,
    )
    assert derive_pregeneration_status(event, issuer, is_new=False) == EarningsEventStatus.FILING_COMPLETE


def test_derive_status_transcript_pending_when_transcript_expected_but_missing():
    issuer = make_issuer(ir_url="https://ir.acme.example.com")
    event = EarningsEvent(
        issuer_id="ACME", period_end_date=date(2026, 3, 31), fiscal_year=2026, fiscal_period_label="Q1 FY2026",
        filings=[make_filing(filing_type=FilingType.FORM_10Q)],
    )
    assert derive_pregeneration_status(event, issuer, is_new=False) == EarningsEventStatus.TRANSCRIPT_PENDING


def test_derive_status_flash_sent_progresses_forward_once_periodic_filing_arrives():
    """A duplicate-notification guard must not block real progress: once
    the 10-Q shows up after a flash already went out, the event needs to
    move on to FILING_COMPLETE so the full report gets generated."""
    issuer = make_issuer(ir_url=None)
    event = EarningsEvent(
        issuer_id="ACME", period_end_date=date(2026, 3, 31), fiscal_year=2026, fiscal_period_label="Q1 FY2026",
        filings=[
            make_filing(filing_type=FilingType.FORM_8K, is_earnings_related=True),
            make_filing(filing_type=FilingType.FORM_10Q, url="https://example.com/10q"),
        ],
        status=EarningsEventStatus.FLASH_SENT,
    )
    assert derive_pregeneration_status(event, issuer, is_new=False) == EarningsEventStatus.FILING_COMPLETE


def test_derive_status_flash_sent_does_not_regress_to_flash_ready():
    """Re-deriving status for an event that already sent its flash, with no
    new periodic filing, must not flip back to FLASH_READY -- that would
    silently trigger a duplicate flash send on the next check cycle."""
    issuer = make_issuer(ir_url=None)
    event = EarningsEvent(
        issuer_id="ACME", period_end_date=date(2026, 3, 31), fiscal_year=2026, fiscal_period_label="Q1 FY2026",
        filings=[make_filing(filing_type=FilingType.FORM_8K, is_earnings_related=True)],
        status=EarningsEventStatus.FLASH_SENT,
    )
    assert derive_pregeneration_status(event, issuer, is_new=False) == EarningsEventStatus.FLASH_SENT


def test_derive_status_never_recomputes_full_report_sent():
    issuer = make_issuer()
    event = EarningsEvent(
        issuer_id="ACME", period_end_date=date(2026, 3, 31), fiscal_year=2026, fiscal_period_label="Q1 FY2026",
        filings=[make_filing(filing_type=FilingType.TRANSCRIPT, is_earnings_related=True)],
        status=EarningsEventStatus.FULL_REPORT_SENT,
    )
    assert derive_pregeneration_status(event, issuer, is_new=False) == EarningsEventStatus.FULL_REPORT_SENT
