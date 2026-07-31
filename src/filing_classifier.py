"""Classifies a discovered document (SEC form, foreign filing, press release,
IR page item, or transcript) and extracts its fiscal period label when
possible.

SEC filings already carry an authoritative form type; this module's main
value is for IR-page and foreign-regulator documents where classification
has to be inferred from title/URL/content heuristics.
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
