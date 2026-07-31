from datetime import date

from src.filing_classifier import (
    classify_eight_k,
    classify_text,
    extract_calendar_year,
    extract_fiscal_period_label,
    extract_quarter_number,
    extract_significant_numbers,
    has_item_202,
    is_earnings_title,
    is_exhibit_99_earnings_content,
    is_exhibit_99_filename,
)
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


def test_extract_quarter_number_and_calendar_year():
    assert extract_quarter_number("Q3 2025 Update") == 3
    assert extract_quarter_number("Notice of Annual General Meeting") is None
    assert extract_calendar_year("Annual Report 2025") == 2025
    assert extract_calendar_year("No year here") is None


# --- Item 2.02 detection -----------------------------------------------


def test_has_item_202_true_when_present_among_multiple_items():
    assert has_item_202(["2.02", "9.01"]) is True


def test_has_item_202_false_when_absent():
    assert has_item_202(["5.02"]) is False


def test_has_item_202_false_for_empty_items():
    assert has_item_202([]) is False


def test_has_item_202_tolerates_whitespace():
    assert has_item_202([" 2.02 ", "9.01"]) is True


# --- Exhibit 99.1 classification ----------------------------------------


def test_is_exhibit_99_filename_matches_common_variants():
    assert is_exhibit_99_filename("ex991.htm") is True
    assert is_exhibit_99_filename("ex-99.1.htm") is True
    assert is_exhibit_99_filename("EX-99.2") is True


def test_is_exhibit_99_filename_rejects_unrelated_exhibits():
    assert is_exhibit_99_filename("ex322.htm") is False
    assert is_exhibit_99_filename("ex101.htm") is False


def test_is_exhibit_99_earnings_content_true_for_results_language():
    text = "For the quarter, revenue increased and diluted earnings per share was $1.20."
    assert is_exhibit_99_earnings_content(text) is True


def test_is_exhibit_99_earnings_content_false_for_unrelated_text():
    assert is_exhibit_99_earnings_content("The board approved a new corporate governance policy.") is False


# --- classify_eight_k (do not treat every 8-K as an earnings announcement) --


def test_classify_eight_k_true_from_item_202_alone():
    is_earnings, reasons = classify_eight_k("Current Report", ["2.02"])
    assert is_earnings is True
    assert any("Item 2.02" in r for r in reasons)


def test_classify_eight_k_true_from_title_alone():
    is_earnings, reasons = classify_eight_k("Results of Operations and Financial Condition", [])
    assert is_earnings is True
    assert any("title" in r for r in reasons)


def test_classify_eight_k_true_from_exhibit_99_content():
    exhibits = {"ex991.htm": "Net income for the fourth quarter was $2.3 million on revenue of $50 million."}
    is_earnings, reasons = classify_eight_k("Current Report", [], exhibits)
    assert is_earnings is True
    assert any("ex991.htm" in r for r in reasons)


def test_classify_eight_k_false_for_unrelated_matter():
    """The default case: an 8-K about a director departure, with no Item
    2.02, no results-of-operations title, and no earnings-flavored
    exhibit, must NOT be classified as an earnings announcement."""
    is_earnings, reasons = classify_eight_k(
        "Departure of Director",
        ["5.02"],
        {"ex101.htm": "The company entered into a separation agreement with its former CFO."},
    )
    assert is_earnings is False
    assert reasons == []


def test_classify_eight_k_ignores_non_99_exhibit_even_with_earnings_words():
    """An exhibit that merely mentions financial terms doesn't count unless
    it's actually an Exhibit 99.x -- otherwise routine legal/compensation
    exhibits that happen to mention 'revenue' would false-positive."""
    exhibits = {"ex101.htm": "This agreement references the company's prior fiscal year revenue for context."}
    is_earnings, reasons = classify_eight_k("Current Report", [], exhibits)
    assert is_earnings is False


# --- Shared numeric-grounding helper -------------------------------------


def test_extract_significant_numbers_ignores_short_tokens():
    numbers = extract_significant_numbers("Q3 results: revenue of $10,432,000, up from $9,876,500.")
    assert "$10,432,000" in numbers
    assert "$9,876,500" in numbers
    assert "Q3" not in numbers
