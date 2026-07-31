from datetime import date, datetime, timezone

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


def test_sec_cik_is_zero_padded_to_ten_digits():
    issuer = make_issuer(sec_cik="353184")
    assert issuer.sec_cik == "0000353184"


def test_sec_cik_none_stays_none():
    issuer = make_issuer(sec_cik=None)
    assert issuer.sec_cik is None


def test_all_tickers_includes_primary_and_aliases():
    issuer = make_issuer(primary_ticker="DRT", aliases=["DRTTF"])
    assert issuer.all_tickers() == ["DRT", "DRTTF"]


def test_filing_dedupe_key_prefers_accession_number():
    filing = Filing(
        issuer_id="ACME",
        source="sec",
        filing_type=FilingType.FORM_10K,
        title="Annual report",
        url="https://example.com/10k.htm",
        filed_at=datetime(2026, 3, 1, tzinfo=timezone.utc),
        accession_number="0001-26-000001",
    )
    assert filing.dedupe_key() == "ACME:sec:0001-26-000001"


def test_filing_dedupe_key_falls_back_to_url_without_accession():
    filing = Filing(
        issuer_id="ACME",
        source="ir_page",
        filing_type=FilingType.PRESS_RELEASE,
        title="Q1 results",
        url="https://example.com/q1.htm",
        filed_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
    )
    assert filing.dedupe_key() == "ACME:ir_page:https://example.com/q1.htm"


def test_earnings_event_key_combines_issuer_and_period():
    event = EarningsEvent(
        issuer_id="ACME",
        fiscal_period_label="Q1 FY2026",
        fiscal_period_end=date(2026, 3, 31),
    )
    assert event.event_key() == "ACME:Q1 FY2026"
