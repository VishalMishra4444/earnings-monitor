import httpx
import respx

from src.foreign_filing_client import ForeignFilingClient
from src.models import ActiveStatus, Issuer, IssuerType, SecurityType

FILINGS_HTML = """
<html><body>
  <a href="/filings/annual-audited-financial-statements-2025.pdf">Annual Audited Financial Statements 2025</a>
  <a href="/filings/notice-of-agm.pdf">Notice of Annual General Meeting</a>
  <a href="/filings/material-change-report.pdf">Material Change Report</a>
</body></html>
"""


def make_issuer(**overrides) -> Issuer:
    defaults = dict(
        canonical_issuer_id="ACME",
        legal_name="Acme Foreign Co.",
        primary_ticker="ACME",
        exchange="TSX",
        country_of_incorporation="Canada (Ontario)",
        reporting_jurisdiction="Canada / SEDAR+",
        issuer_type=IssuerType.FOREIGN_NON_SEC,
        active_status=ActiveStatus.ACTIVE,
        security_type=SecurityType.COMMON_STOCK,
        filings_url="https://acme.example.com/statutory-filings",
    )
    defaults.update(overrides)
    return Issuer(**defaults)


@respx.mock
def test_get_recent_filings_filters_to_relevant_keywords():
    respx.get("https://acme.example.com/statutory-filings").mock(
        return_value=httpx.Response(200, text=FILINGS_HTML)
    )
    client = ForeignFilingClient(requests_per_second=1000)

    filings = client.get_recent_filings(make_issuer())

    titles = {f.title for f in filings}
    assert "Annual Audited Financial Statements 2025" in titles
    assert "Material Change Report" in titles
    assert "Notice of Annual General Meeting" not in titles
    client.close()


def test_get_recent_filings_returns_empty_without_filings_url():
    client = ForeignFilingClient(requests_per_second=1000)
    assert client.get_recent_filings(make_issuer(filings_url=None)) == []
    client.close()


@respx.mock
def test_get_recent_filings_tags_source_as_foreign_regulator():
    respx.get("https://acme.example.com/statutory-filings").mock(
        return_value=httpx.Response(200, text=FILINGS_HTML)
    )
    client = ForeignFilingClient(requests_per_second=1000)

    filings = client.get_recent_filings(make_issuer())

    assert all(f.source == "foreign_regulator" for f in filings)
    assert all(f.issuer_id == "ACME" for f in filings)
    client.close()
