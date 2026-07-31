import httpx
import respx

from src.models import ActiveStatus, Issuer, IssuerType, SecurityType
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
        expected_forms=["10-Q"],
    )
    defaults.update(overrides)
    return Issuer(**defaults)


SUBMISSIONS_PAYLOAD = {
    "cik": "353184",
    "filings": {
        "recent": {
            "form": ["10-Q", "8-K"],
            "accessionNumber": ["0001437749-26-000001", "0001437749-26-000002"],
            "filingDate": ["2026-05-01", "2026-04-15"],
            "primaryDocument": ["airt20260331_10q.htm", "airt_8k.htm"],
            "primaryDocDescription": ["10-Q", "8-K"],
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
def test_get_recent_filings_filters_by_expected_forms_and_builds_url():
    respx.get("https://data.sec.gov/submissions/CIK0000353184.json").mock(
        return_value=httpx.Response(200, json=SUBMISSIONS_PAYLOAD)
    )
    client = SecClient(user_agent="test/1.0 (contact: test@example.com)", requests_per_second=1000)
    issuer = make_issuer()

    filings = client.get_recent_filings(issuer)

    assert len(filings) == 1
    filing = filings[0]
    assert filing.accession_number == "0001437749-26-000001"
    assert filing.url == (
        "https://www.sec.gov/Archives/edgar/data/353184/000143774926000001/airt20260331_10q.htm"
    )
    assert filing.issuer_id == "ACME"
    client.close()


def test_get_recent_filings_returns_empty_list_without_cik():
    client = SecClient(user_agent="test/1.0 (contact: test@example.com)", requests_per_second=1000)
    issuer = make_issuer(sec_cik=None)

    assert client.get_recent_filings(issuer) == []
    client.close()


@respx.mock
def test_get_recent_filings_uses_all_forms_when_no_expected_forms_set():
    respx.get("https://data.sec.gov/submissions/CIK0000353184.json").mock(
        return_value=httpx.Response(200, json=SUBMISSIONS_PAYLOAD)
    )
    client = SecClient(user_agent="test/1.0 (contact: test@example.com)", requests_per_second=1000)
    issuer = make_issuer(expected_forms=[])

    filings = client.get_recent_filings(issuer, forms=["10-Q", "8-K"])

    assert len(filings) == 2
    client.close()
