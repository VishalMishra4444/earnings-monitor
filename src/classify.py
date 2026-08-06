"""Earnings-relevance classification and fiscal-period labeling.

Two responsibilities:

1. Deciding whether an 8-K/6-K is actually an earnings announcement (most
   are not), using EDGAR's own Item metadata plus title/exhibit heuristics.
   10-Q/10-K/20-F/40-F are always earnings-related (they're periodic
   financial reports by definition) so this only matters for current
   reports.
2. Computing a fiscal quarter/year label from a period-end date and an
   issuer's fiscal-year-end month, so a non-calendar-fiscal-year issuer
   (e.g. Pro-Dex, FYE June 30) is labeled correctly.
"""
from __future__ import annotations

import calendar
import re
from datetime import date

ITEM_202_RESULTS_OF_OPERATIONS = "2.02"

_RESULTS_TITLE_KEYWORDS = (
    "results of operations",
    "financial condition",
)

EARNINGS_KEYWORDS = (
    "earnings",
    "quarterly results",
    "annual results",
    "financial results",
    "reports fourth quarter",
    "reports first quarter",
    "reports second quarter",
    "reports third quarter",
    "full year results",
    "interim results",
    "annual report",
    "material change",
)

_EXHIBIT_99_FILENAME_PATTERN = re.compile(r"ex-?99", re.IGNORECASE)

_EXHIBIT_EARNINGS_CONTENT_KEYWORDS = (
    "revenue",
    "net income",
    "net loss",
    "diluted earnings per share",
    "earnings per share",
    "gross margin",
    "operating income",
    "quarterly results",
    "fiscal year",
    "guidance",
)


def has_item_202(items: list[str]) -> bool:
    return ITEM_202_RESULTS_OF_OPERATIONS in {item.strip() for item in items}


def is_earnings_title(title: str) -> bool:
    lowered = title.lower()
    return any(k in lowered for k in _RESULTS_TITLE_KEYWORDS) or any(k in lowered for k in EARNINGS_KEYWORDS)


def is_exhibit_99_filename(name: str) -> bool:
    return bool(_EXHIBIT_99_FILENAME_PATTERN.search(name))


def is_exhibit_99_earnings_content(text: str) -> bool:
    lowered = text.lower()
    return any(k in lowered for k in _EXHIBIT_EARNINGS_CONTENT_KEYWORDS)


def classify_current_report(title: str, items: list[str]) -> tuple[bool, list[str]]:
    """Decide whether an 8-K/6-K is an earnings announcement.

    Returns (is_earnings, reasons); every matched rule is included in
    `reasons` so the decision is auditable. An 8-K/6-K with none of these
    signals returns (False, []) and is recorded as seen but never surfaced
    as an earnings event.
    """
    reasons: list[str] = []
    if has_item_202(items):
        reasons.append("Item 2.02 (Results of Operations and Financial Condition) present")
    if is_earnings_title(title):
        reasons.append("filing title indicates results of operations or financial condition")
    return (len(reasons) > 0, reasons)


def is_relevant_foreign_filing(title: str) -> bool:
    """Whether a link on a SEDAR+/statutory-filings or IR page looks like an
    earnings-related document worth tracking."""
    lowered = title.lower()
    keywords = EARNINGS_KEYWORDS + (
        "interim",
        "quarterly",
        "financial statement",
        "md&a",
        "management's discussion",
        "press release",
    )
    return any(k in lowered for k in keywords)


# --- Fiscal period labeling -------------------------------------------------


def fiscal_year_for_period_end(period_end: date, fiscal_year_end_month: int) -> int:
    """The fiscal year (labeled by the calendar year in which it ends) that
    a given period-end date falls within."""
    if period_end.month <= fiscal_year_end_month:
        return period_end.year
    return period_end.year + 1


def fiscal_quarter_for_period_end(period_end: date, fiscal_year_end_month: int) -> int:
    """1-4: how many quarters into the fiscal year this period end falls."""
    fiscal_year_start_month = fiscal_year_end_month % 12 + 1
    months_into_fiscal_year = (period_end.month - fiscal_year_start_month) % 12
    return months_into_fiscal_year // 3 + 1


_ANNUAL_FORMS = {"10-K", "40-F", "20-F"}

_QUARTER_PATTERN = re.compile(
    r"\b(Q[1-4]|first quarter|second quarter|third quarter|fourth quarter)\b", re.IGNORECASE
)
_YEAR_PATTERN = re.compile(r"\b(?:FY ?)?(20\d{2})\b")
_QUARTER_NUMBERS = {
    "q1": 1, "first quarter": 1,
    "q2": 2, "second quarter": 2,
    "q3": 3, "third quarter": 3,
    "q4": 4, "fourth quarter": 4,
}


def _label_from_period_end(period_end: date, form_type: str, fiscal_year_end_month: int) -> str:
    fiscal_year = fiscal_year_for_period_end(period_end, fiscal_year_end_month)
    base_form = form_type[:-2] if form_type.upper().endswith("/A") else form_type
    if base_form.upper() in _ANNUAL_FORMS:
        return f"FY{fiscal_year}"
    quarter = fiscal_quarter_for_period_end(period_end, fiscal_year_end_month)
    return f"Q{quarter} FY{fiscal_year}"


def _label_from_title(title: str, fallback_date: date | None) -> str | None:
    """Best-effort period extraction from free text (used for foreign/IR
    sources with no structured period-end metadata)."""
    quarter_match = _QUARTER_PATTERN.search(title)
    year_match = _YEAR_PATTERN.search(title)

    year = int(year_match.group(1)) if year_match else (fallback_date.year if fallback_date else None)
    if year is None:
        return None

    if quarter_match:
        quarter = _QUARTER_NUMBERS.get(quarter_match.group(1).lower())
        if quarter:
            return f"Q{quarter} FY{year}"
    return f"FY{year}"


def compute_period_label(
    *,
    period_end: date | None,
    form_type: str,
    fiscal_year_end_month: int = 12,
    title: str = "",
    filed_date: date | None = None,
) -> str:
    """A human-readable fiscal period label like "Q2 FY2026" or "FY2026".

    Prefers the authoritative period-end date (SEC filings always have
    one); falls back to extracting a quarter/year from the title for
    sources with no structured metadata (foreign/IR pages), and finally to
    the filed-on date's year so two same-day filings for genuinely
    different periods are never accidentally merged into one event.
    """
    if period_end is not None:
        return _label_from_period_end(period_end, form_type, fiscal_year_end_month)
    title_label = _label_from_title(title, filed_date)
    if title_label is not None:
        return title_label
    if filed_date is not None:
        return f"FY{filed_date.year} (undated)"
    return "Unknown period"


def _last_day_of_month(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


# --- Amendment materiality --------------------------------------------------

_NUMBER_PATTERN = re.compile(r"\$?\d[\d,]*(?:\.\d+)?%?")
_MIN_DIGITS_TO_CHECK = 3  # ignore short numbers like "10-K", "Q3", list markers


def extract_significant_numbers(text: str) -> set[str]:
    numbers = set()
    for match in _NUMBER_PATTERN.findall(text):
        digits = re.sub(r"[^\d]", "", match)
        if len(digits) >= _MIN_DIGITS_TO_CHECK:
            numbers.add(match)
    return numbers


def differs_materially(original_text: str, amended_text: str) -> bool:
    """Whether an amendment changed at least one figure, rather than being a
    typo/formatting-only correction. A simple numeric-grounding diff:
    conservative by design (a false positive just re-sends an amendment
    notice; a false negative would silently hide a real correction, which
    is worse), so any change to the significant-number set counts."""
    return extract_significant_numbers(original_text) != extract_significant_numbers(amended_text)
