"""Classifies a discovered document (SEC form, foreign filing, press release,
IR page item, or transcript) and extracts fiscal-period signals from titles.

SEC filings already carry an authoritative form type; this module's main
value is twofold:

1. Deciding whether an 8-K/6-K is actually an earnings announcement (most
   are not) using EDGAR's own Item metadata plus title/exhibit heuristics.
2. Best-effort period extraction for IR-page and foreign-regulator
   documents, which carry no structured period metadata the way an SEC
   filing's `reportDate` does.
"""
from __future__ import annotations

import re
from datetime import date

from src.models import FilingType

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
)

_TRANSCRIPT_KEYWORDS = ("transcript", "conference call", "webcast replay")

_ANNUAL_REPORT_KEYWORDS = ("annual information form", "annual report", "aif")
_MDA_KEYWORDS = ("management's discussion and analysis", "md&a", "mda")

_QUARTER_PATTERN = re.compile(r"\b(Q[1-4]|first quarter|second quarter|third quarter|fourth quarter)\b", re.IGNORECASE)
_FISCAL_YEAR_PATTERN = re.compile(r"\b(FY ?20\d{2}|20\d{2})\b")

_QUARTER_LABELS = {
    "q1": "Q1",
    "first quarter": "Q1",
    "q2": "Q2",
    "second quarter": "Q2",
    "q3": "Q3",
    "third quarter": "Q3",
    "q4": "Q4",
    "fourth quarter": "Q4",
}
_QUARTER_NUMBERS = {"q1": 1, "first quarter": 1, "q2": 2, "second quarter": 2, "q3": 3, "third quarter": 3, "q4": 4, "fourth quarter": 4}


def classify_text(title: str) -> FilingType:
    lowered = title.lower()
    if any(k in lowered for k in _TRANSCRIPT_KEYWORDS):
        return FilingType.TRANSCRIPT
    if any(k in lowered for k in EARNINGS_KEYWORDS):
        return FilingType.PRESS_RELEASE
    if any(k in lowered for k in _ANNUAL_REPORT_KEYWORDS):
        return FilingType.ANNUAL_INFORMATION_FORM
    if any(k in lowered for k in _MDA_KEYWORDS):
        return FilingType.MDA
    return FilingType.OTHER


def extract_quarter_number(title: str) -> int | None:
    match = _QUARTER_PATTERN.search(title)
    if not match:
        return None
    return _QUARTER_NUMBERS.get(match.group(1).lower())


def extract_calendar_year(title: str) -> int | None:
    match = _FISCAL_YEAR_PATTERN.search(title)
    if not match:
        return None
    return int(match.group(1).replace("FY", "").replace(" ", ""))


def extract_fiscal_period_label(title: str, fallback_date: date | None = None) -> str | None:
    """Best-effort extraction of a fiscal period label like "Q2 FY2026" from a title."""
    quarter_match = _QUARTER_PATTERN.search(title)
    year_match = _FISCAL_YEAR_PATTERN.search(title)

    quarter_label = None
    if quarter_match:
        quarter_label = _QUARTER_LABELS.get(quarter_match.group(1).lower())

    year_label = None
    if year_match:
        year_label = year_match.group(1).replace("FY", "").replace(" ", "")

    if not year_label and fallback_date is not None:
        year_label = str(fallback_date.year)

    if quarter_label and year_label:
        return f"{quarter_label} FY{year_label}"
    if year_label and not quarter_label:
        return f"FY{year_label}"
    return None


# --- 8-K / 6-K earnings classification -------------------------------------
#
# The SEC's own EDGAR metadata is the most reliable signal available: the
# "items" field on an 8-K filing lists the Item numbers checked on the
# filing's cover page (e.g. "2.02,9.01"), with no content parsing required.
# Item 2.02 is "Results of Operations and Financial Condition" -- the item
# a company checks specifically to furnish earnings results. Most 8-Ks are
# about unrelated matters (director changes, agreements, etc.) and must not
# be treated as earnings announcements.

ITEM_202_RESULTS_OF_OPERATIONS = "2.02"

_RESULTS_TITLE_KEYWORDS = (
    "results of operations",
    "financial condition",
    "results of operations and financial condition",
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
    """True if EDGAR's own Item metadata for an 8-K includes Item 2.02."""
    return ITEM_202_RESULTS_OF_OPERATIONS in {item.strip() for item in items}


def is_earnings_title(title: str) -> bool:
    lowered = title.lower()
    return any(keyword in lowered for keyword in _RESULTS_TITLE_KEYWORDS) or any(
        keyword in lowered for keyword in EARNINGS_KEYWORDS
    )


def is_exhibit_99_filename(name: str) -> bool:
    """True for filenames/descriptions that look like an Exhibit 99.x
    (the conventional exhibit number for a press release or financial
    statements furnished with an 8-K/6-K)."""
    return bool(_EXHIBIT_99_FILENAME_PATTERN.search(name))


def is_exhibit_99_earnings_content(text: str) -> bool:
    """True if an Exhibit 99.x's own text reads like quarterly/annual results."""
    lowered = text.lower()
    return any(keyword in lowered for keyword in _EXHIBIT_EARNINGS_CONTENT_KEYWORDS)


def classify_eight_k(
    title: str,
    items: list[str],
    exhibits: dict[str, str] | None = None,
) -> tuple[bool, list[str]]:
    """Decide whether an 8-K/6-K is an earnings announcement.

    Returns (is_earnings, reasons). Every rule that matched is included in
    `reasons` so the decision is auditable/loggable rather than a black box.
    Does NOT treat every 8-K as an earnings announcement -- an 8-K with none
    of these signals returns (False, []).
    """
    reasons: list[str] = []

    if has_item_202(items):
        reasons.append("Item 2.02 (Results of Operations and Financial Condition) present")

    if is_earnings_title(title):
        reasons.append("filing title indicates results of operations or financial condition")

    for name, text in (exhibits or {}).items():
        if is_exhibit_99_filename(name) and is_exhibit_99_earnings_content(text):
            reasons.append(f"exhibit '{name}' contains quarterly/annual results content")

    return (len(reasons) > 0, reasons)


# --- Shared numeric-grounding helper ----------------------------------------

_NUMBER_PATTERN = re.compile(r"\$?\d[\d,]*(?:\.\d+)?%?")
_MIN_DIGITS_TO_CHECK = 3  # ignore small numbers like "10-K", "Q3", list markers


def extract_significant_numbers(text: str) -> set[str]:
    """Extract numeric tokens worth fact-checking (ignores short numbers like
    quarter/form labels). Shared by report_validator (report fact-checking)
    and period_matcher (amendment materiality checks) so both use the same
    definition of "a number worth comparing"."""
    numbers = set()
    for match in _NUMBER_PATTERN.findall(text):
        digits = re.sub(r"[^\d]", "", match)
        if len(digits) >= _MIN_DIGITS_TO_CHECK:
            numbers.add(match)
    return numbers
