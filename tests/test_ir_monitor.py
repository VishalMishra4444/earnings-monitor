import httpx
import respx

from src.ir_monitor import IrMonitor
from src.models import ActiveStatus, Issuer, IssuerType, SecurityType

IR_HTML = """
<html><body>
  <a href="/news/q1-2026-results">Acme Reports First Quarter 2026 Financial Results</a>
  <a href="/news/annual-meeting">Notice of Annual General Meeting</a>
  <a href="/news/q1-2026-transcript">Q1 FY2026 Earnings Call Transcript</a>
</body></html>
"""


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
        ir_url="https://ir.acme.example.com/news",
    )
    defaults.update(overrides)
    return Issuer(**defaults)


@respx.mock
def test_find_earnings_announcements_filters_to_earnings_keywords():
    respx.get("https://ir.acme.example.com/news").mock(return_value=httpx.Response(200, text=IR_HTML))
    monitor = IrMonitor(requests_per_second=1000)

    results = monitor.find_earnings_announcements(make_issuer())

    titles = {f.title for f in results}
    assert "Acme Reports First Quarter 2026 Financial Results" in titles
    assert "Notice of Annual General Meeting" not in titles
    monitor.close()


def test_find_earnings_announcements_returns_empty_without_ir_url():
    monitor = IrMonitor(requests_per_second=1000)
    assert monitor.find_earnings_announcements(make_issuer(ir_url=None)) == []
    monitor.close()


@respx.mock
def test_find_earnings_announcements_resolves_absolute_urls():
    respx.get("https://ir.acme.example.com/news").mock(return_value=httpx.Response(200, text=IR_HTML))
    monitor = IrMonitor(requests_per_second=1000)

    results = monitor.find_earnings_announcements(make_issuer())

    urls = {f.url for f in results}
    assert "https://ir.acme.example.com/news/q1-2026-results" in urls
    monitor.close()
