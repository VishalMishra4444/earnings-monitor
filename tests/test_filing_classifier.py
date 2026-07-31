from datetime import date

from src.filing_classifier import classify_text, extract_fiscal_period_label
from src.models import FilingType


def test_classify_transcript():
    assert classify_text("Q2 FY2026 Earnings Call Transcript") == FilingType.TRANSCRIPT


def test_classify_press_release():
    assert (
        classify_text("Company Reports Second Quarter 2026 Financial Results")
        == FilingType.PRESS_RELEASE
    )


def test_classify_annual_information_form():
    assert classify_text("Annual Information Form") == FilingType.ANNUAL_INFORMATION_FORM


def test_classify_mda():
    assert classify_text("Management's Discussion and Analysis") == FilingType.MDA


def test_classify_other_for_unrelated_title():
    assert classify_text("Notice of Annual General Meeting") == FilingType.OTHER


def test_extract_period_with_quarter_and_year():
    label = extract_fiscal_period_label("Company Reports Second Quarter 2026 Results")
    assert label == "Q2 FY2026"


def test_extract_period_with_short_quarter_form():
    label = extract_fiscal_period_label("Q3 2025 Update")
    assert label == "Q3 FY2025"


def test_extract_period_year_only():
    label = extract_fiscal_period_label("Annual Report 2025")
    assert label == "FY2025"


def test_extract_period_uses_fallback_date_when_no_year_in_title():
    label = extract_fiscal_period_label("Quarterly Update", fallback_date=date(2026, 6, 15))
    assert label == "FY2026"


def test_extract_period_returns_none_when_nothing_found():
    assert extract_fiscal_period_label("Totally unrelated title") is None
