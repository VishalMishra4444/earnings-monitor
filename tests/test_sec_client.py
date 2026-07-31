from datetime import datetime, timezone

import httpx
import respx

from src.models import ActiveStatus, Filing, FilingType, Issuer, IssuerType, SecurityType
from src.sec_client import SecClient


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
        sec_cik="353184",
        expected_forms=["10-Q"],  # deliberately narrower than MONITORED_FORMS
    )
    defaults.update(overrides)
    return Issuer(**defaults)


SUBMISSIONS_PAYLOAD = {
    "cik": "353184",
    "filings": {
        "recent": {
            "form": ["10-Q", "8-K", "8-K", "DEF 14A"],
            "accessionNumber": [
                "0001437749-26-000001",
                "0001437749-26-000002",
                "0001437749-26-000003",
                "0001437749-26-000004",
            ],
            "filingDate": ["2026-05-01", "2026-05-01", "2026-02-10", "2026-03-01"],
            "reportDate": ["2026-03-31", "2026-03-31", "", ""],
            "items": ["", "2.02,9.01", "5.02", ""],
            "primaryDocument": ["airt20260331_10q.htm", "airt_8k_earnings.htm", "airt_8k_director.htm", "proxy.htm"],
            "primaryDocDescription": ["10-Q", "Results of Operations and Financial Condition", "Departure of Director", "DEF 14A"],
        }
    },
}


@respx.mock
def test_get_submissions_returns_parsed_json():
    respx.get("https://data.sec.gov/submissions/CIK0000353184.json").mock(
        return_value=httpx.Response(200, json=SUBMISSIONS_PAYLOAD)
    )
    client = SecClient(user_agent="test/1.0 (contact: test@example.com)", requests_per_second=1000)

    data = client.get_submissions("353184")

    assert data["cik"] == "353184"
    client.close()


@respx.mock
def test_get_recent_filings_uses_fixed_monitored_forms_regardless_of_issuer_expected_forms():
    """The six monitored forms are a fixed application-wide list -- an
    issuer's narrower Phase-1 `expected_forms` must not suppress any of
    them, and non-monitored forms (e.g. DEF 14A) must never be returned."""
    respx.get("https://data.sec.gov/submissions/CIK0000353184.json").mock(
        return_value=httpx.Response(200, json=SUBMISSIONS_PAYLOAD)
    )
    client = SecClient(user_agent="test/1.0 (contact: test@example.com)", requests_per_second=1000)
    issuer = make_issuer()  # expected_forms=["10-Q"] only

    filings = client.get_recent_filings(issuer)

    forms_seen = {f.filing_form for f in filings}
    assert forms_seen == {"10-Q", "8-K"}
    assert "DEF 14A" not in forms_seen
    client.close()


@respx.mock
def test_get_recent_filings_captures_report_date_as_period_end():
    respx.get("https://data.sec.gov/submissions/CIK0000353184.json").mock(
        return_value=httpx.Response(200, json=SUBMISSIONS_PAYLOAD)
    )
    client = SecClient(user_agent="test/1.0 (contact: test@example.com)", requests_per_second=1000)
    issuer = make_issuer()

    filings = client.get_recent_filings(issuer)
    ten_q = next(f for f in filings if f.filing_form == "10-Q")

    assert ten_q.fiscal_period_end.isoformat() == "2026-03-31"
    assert ten_q.accession_number == "0001437749-26-000001"
    assert ten_q.url == (
        "https://www.sec.gov/Archives/edgar/data/353184/000143774926000001/airt20260331_10q.htm"
    )
    client.close()


@respx.mock
def test_eight_k_with_item_202_is_marked_earnings_related():
    respx.get("https://data.sec.gov/submissions/CIK0000353184.json").mock(
        return_value=httpx.Response(200, json=SUBMISSIONS_PAYLOAD)
    )
    client = SecClient(user_agent="test/1.0 (contact: test@example.com)", requests_per_second=1000)
    issuer = make_issuer()

    filings = client.get_recent_filings(issuer)
    earnings_8k = next(f for f in filings if f.accession_number == "0001437749-26-000002")

    assert earnings_8k.items == ["2.02", "9.01"]
    assert earnings_8k.is_earnings_related is True
    assert "Item 2.02" in earnings_8k.classification_reasons[0]
    client.close()


@respx.mock
def test_eight_k_without_earnings_signal_is_not_marked_earnings_related():
    """Not every 8-K is an earnings announcement: a director-departure
    8-K (Item 5.02, no results-of-operations title) must not be flagged."""
    respx.get("https://data.sec.gov/submissions/CIK0000353184.json").mock(
        return_value=httpx.Response(200, json=SUBMISSIONS_PAYLOAD)
    )
    client = SecClient(user_agent="test/1.0 (contact: test@example.com)", requests_per_second=1000)
    issuer = make_issuer()

    filings = client.get_recent_filings(issuer)
    director_8k = next(f for f in filings if f.accession_number == "0001437749-26-000003")

    assert director_8k.is_earnings_related is False
    client.close()


def test_get_recent_filings_returns_empty_list_without_cik():
    client = SecClient(user_agent="test/1.0 (contact: test@example.com)", requests_per_second=1000)
    issuer = make_issuer(sec_cik=None)

    assert client.get_recent_filings(issuer) == []
    client.close()


@respx.mock
def test_get_filing_exhibits_discovers_exhibit_99_documents():
    index_payload = {
        "directory": {
            "item": [
                {"name": "airt_8k_earnings.htm", "type": "8-K"},
                {"name": "ex991.htm", "type": "EX-99.1"},
                {"name": "ex322.htm", "type": "EX-32.2"},
            ]
        }
    }
    respx.get(
        "https://www.sec.gov/Archives/edgar/data/353184/000143774926000002/index.json"
    ).mock(return_value=httpx.Response(200, json=index_payload))

    client = SecClient(user_agent="test/1.0 (contact: test@example.com)", requests_per_second=1000)
    issuer = make_issuer()

    parent_filing = Filing(
        issuer_id="ACME",
        source="sec",
        filing_type=FilingType.FORM_8K,
        filing_form="8-K",
        title="Results of Operations and Financial Condition",
        url="https://www.sec.gov/Archives/edgar/data/353184/000143774926000002/airt_8k_earnings.htm",
        accession_number="0001437749-26-000002",
        items=["2.02", "9.01"],
        filed_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
        is_earnings_related=True,
    )

    exhibits = client.get_filing_exhibits(issuer, parent_filing)

    assert len(exhibits) == 1
    assert exhibits[0].url.endswith("ex991.htm")
    assert exhibits[0].is_earnings_related is False  # confirmed later once content is fetched
    client.close()
