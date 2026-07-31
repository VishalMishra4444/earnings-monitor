from datetime import date, datetime, timezone

import pytest

from src.models import (
    ActiveStatus,
    EarningsEvent,
    Filing,
    FilingType,
    Issuer,
    IssuerType,
    SecurityType,
)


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
    )
    defaults.update(overrides)
    return Issuer(**defaults)


def make_filing(**overrides) -> Filing:
    defaults = dict(
        issuer_id="ACME",
        source="sec",
        filing_type=FilingType.FORM_10Q,
        title="Q1 results",
        url="https://example.com/q1.htm",
        filed_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
    )
    defaults.update(overrides)
    return Filing(**defaults)


def make_event(**overrides) -> EarningsEvent:
    defaults = dict(
        issuer_id="ACME",
        period_end_date=date(2026, 3, 31),
        fiscal_quarter=1,
        fiscal_year=2026,
        fiscal_period_label="Q1 FY2026",
    )
    defaults.update(overrides)
    return EarningsEvent(**defaults)


def test_sec_cik_is_zero_padded_to_ten_digits():
    issuer = make_issuer(sec_cik="353184")
    assert issuer.sec_cik == "0000353184"


def test_sec_cik_none_stays_none():
    issuer = make_issuer(sec_cik=None)
    assert issuer.sec_cik is None


def test_fiscal_year_end_month_defaults_to_december():
    assert make_issuer().fiscal_year_end_month == 12


def test_fiscal_year_end_month_rejects_out_of_range_values():
    with pytest.raises(ValueError):
        make_issuer(fiscal_year_end_month=13)
    with pytest.raises(ValueError):
        make_issuer(fiscal_year_end_month=0)


def test_all_tickers_includes_primary_and_aliases():
    issuer = make_issuer(primary_ticker="DRT", aliases=["DRTTF"])
    assert issuer.all_tickers() == ["DRT", "DRTTF"]


def test_filing_dedupe_key_prefers_accession_and_document_id():
    filing = make_filing(
        filing_type=FilingType.FORM_10K,
        accession_number="0001-26-000001",
        document_id="0001-26-000001:10k.htm",
    )
    assert filing.dedupe_key() == "ACME:sec:0001-26-000001:0001-26-000001:10k.htm"


def test_filing_dedupe_key_falls_back_to_url_without_accession():
    filing = make_filing(source="ir_page", filing_type=FilingType.PRESS_RELEASE)
    assert filing.dedupe_key() == "ACME:ir_page:https://example.com/q1.htm"


def test_filing_is_amendment_true_for_slash_a_form():
    filing = make_filing(filing_form="10-Q/A")
    assert filing.is_amendment is True


def test_filing_is_amendment_false_for_original_form():
    filing = make_filing(filing_form="10-Q")
    assert filing.is_amendment is False


def test_filing_is_amendment_false_when_form_unset():
    filing = make_filing(filing_form=None)
    assert filing.is_amendment is False


def test_earnings_event_key_combines_issuer_and_period_end_date():
    event = make_event(period_end_date=date(2026, 3, 31))
    assert event.event_key() == "ACME:2026-03-31"


def test_has_periodic_filing_true_for_10q():
    event = make_event(filings=[make_filing(filing_type=FilingType.FORM_10Q)])
    assert event.has_periodic_filing() is True


def test_has_periodic_filing_false_for_press_release_only():
    event = make_event(filings=[make_filing(filing_type=FilingType.PRESS_RELEASE)])
    assert event.has_periodic_filing() is False


def test_has_earnings_release_checks_is_earnings_related_flag():
    event = make_event(filings=[make_filing(filing_type=FilingType.FORM_8K, is_earnings_related=True)])
    assert event.has_earnings_release() is True


def test_has_earnings_release_false_when_no_filing_marked():
    event = make_event(filings=[make_filing(filing_type=FilingType.FORM_8K, is_earnings_related=False)])
    assert event.has_earnings_release() is False
