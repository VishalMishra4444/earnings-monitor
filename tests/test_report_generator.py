from datetime import date, datetime, timezone
from pathlib import Path

from src.document_parser import ParsedDocument
from src.models import (
    ActiveStatus,
    EarningsEvent,
    Filing,
    FilingType,
    Issuer,
    IssuerType,
    SecurityType,
)
from src.report_generator import ReportGenerator, choose_report_kind

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"


class FakeLlmClient:
    def __init__(self, response: str = "# Fake report\n\nBody text.") -> None:
        self.response = response
        self.calls: list[dict] = []

    def complete(self, *, system: str, prompt: str) -> str:
        self.calls.append({"system": system, "prompt": prompt})
        return self.response


def make_issuer() -> Issuer:
    return Issuer(
        canonical_issuer_id="ACME",
        legal_name="Acme, Inc.",
        primary_ticker="ACME",
        aliases=["ACMEX"],
        exchange="Nasdaq",
        country_of_incorporation="United States (Delaware)",
        reporting_jurisdiction="US / SEC",
        issuer_type=IssuerType.DOMESTIC,
        active_status=ActiveStatus.ACTIVE,
        security_type=SecurityType.COMMON_STOCK,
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


def make_filing(filing_type: FilingType) -> Filing:
    return Filing(
        issuer_id="ACME",
        source="sec",
        filing_type=filing_type,
        title="Q1 2026 Results",
        url="https://example.com/q1.htm",
        filed_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
    )


def test_choose_report_kind_prefers_full_report_for_periodic_filings():
    event = make_event(filings=[make_filing(FilingType.FORM_10Q)])
    assert choose_report_kind(event) == "full_earnings_report"


def test_choose_report_kind_uses_flash_for_press_release_only():
    event = make_event(filings=[make_filing(FilingType.PRESS_RELEASE)])
    assert choose_report_kind(event) == "earnings_flash"


def test_choose_report_kind_defaults_to_filing_alert():
    event = make_event(filings=[make_filing(FilingType.FORM_8K)])
    assert choose_report_kind(event) == "filing_alert"


def test_generate_renders_template_and_stores_result_on_flash_field():
    llm = FakeLlmClient(response="# Report\n\nRevenue was strong.")
    generator = ReportGenerator(llm, PROMPTS_DIR)
    issuer = make_issuer()
    event = make_event(filings=[make_filing(FilingType.PRESS_RELEASE)])
    sources = {"https://example.com/q1.htm": ParsedDocument(text="Revenue was strong this quarter.")}

    markdown = generator.generate(issuer, event, sources)

    assert markdown == "# Report\n\nRevenue was strong."
    assert event.flash_report_markdown == markdown
    assert event.full_report_markdown is None
    assert len(llm.calls) == 1
    assert "Acme, Inc." in llm.calls[0]["prompt"]


def test_generate_full_report_stores_on_full_report_field():
    llm = FakeLlmClient()
    generator = ReportGenerator(llm, PROMPTS_DIR)
    issuer = make_issuer()
    event = make_event(filings=[make_filing(FilingType.FORM_10Q)])

    generator.generate(issuer, event, {}, kind="full_earnings_report")

    assert event.full_report_markdown == llm.response
    assert event.flash_report_markdown is None


def test_generate_respects_explicit_kind_override():
    llm = FakeLlmClient()
    generator = ReportGenerator(llm, PROMPTS_DIR)
    issuer = make_issuer()
    event = make_event(filings=[make_filing(FilingType.FORM_8K)])

    generator.generate(issuer, event, {}, kind="full_earnings_report")

    assert event.full_report_markdown == llm.response
