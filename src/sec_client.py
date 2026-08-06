"""Client for the SEC EDGAR submissions and filing-index APIs.

Covers every monitored company that has a CIK -- domestic issuers and
SEC-registered foreign private issuers alike (their 20-F/6-K/40-F filings
are pulled the same way). foreign_client.py only handles the small number
of companies with no SEC nexus at all.

SEC's fair-access policy requires a descriptive User-Agent with a working
contact email on every request, and recommends staying under ~10 requests/
second; ThrottledClient keeps us well below that and retries transient
failures with exponential backoff.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Optional

import httpx

from src.classify import classify_current_report, is_exhibit_99_filename
from src.config import Company
from src.fetching import ThrottledClient

logger = logging.getLogger(__name__)

SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
FILING_INDEX_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{accession_no_dashes}/index.json"

# The fixed set of forms this application monitors for every SEC filer.
# Amendments ("/A" suffix) are monitored too, so a correction is never missed.
MONITORED_FORMS = ("8-K", "10-Q", "10-K", "6-K", "20-F", "40-F")
_CURRENT_REPORT_FORMS = frozenset({"8-K", "8-K/A", "6-K", "6-K/A"})


@dataclass
class RawFiling:
    """A candidate filing discovered from a source, not yet persisted."""

    ticker: str
    source: str  # "sec" | "foreign"
    form_type: str
    title: str
    url: str
    accession_number: Optional[str] = None
    filing_date: Optional[date] = None
    period_end_date: Optional[date] = None
    items: list[str] = field(default_factory=list)
    is_earnings_related: bool = True
    classification_reasons: list[str] = field(default_factory=list)
    exhibit_of: Optional[str] = None  # accession number this exhibit belongs to, if a discovered exhibit

    @property
    def is_amendment(self) -> bool:
        return self.form_type.upper().endswith("/A")

    def dedupe_key(self) -> str:
        if self.accession_number:
            return f"{self.ticker}:{self.source}:{self.accession_number}:{self.url}"
        return f"{self.ticker}:{self.source}:{self.url}"


class SecClient:
    def __init__(
        self,
        user_agent: str,
        requests_per_second: float = 4.0,
        timeout_seconds: float = 30.0,
        max_retries: int = 5,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self.http = ThrottledClient(
            user_agent, requests_per_second, timeout_seconds, max_retries, client=client
        )

    def get_submissions(self, cik: str) -> dict[str, Any]:
        response = self.http.get(SUBMISSIONS_URL.format(cik=cik.zfill(10)))
        return response.json()

    def get_recent_filings(self, company: Company) -> list[RawFiling]:
        """Return recent filings among the monitored forms, each annotated
        with EDGAR's own reportDate (period end) and, for 8-K/6-K filings,
        the checked Item numbers -- no content parsing required for either
        signal. An 8-K/6-K is marked is_earnings_related only when Item 2.02
        is present or the title itself indicates results of operations;
        exhibit-content confirmation happens separately via get_filing_exhibits.
        """
        if not company.sec_cik:
            return []

        wanted_forms = set(MONITORED_FORMS) | {f"{f}/A" for f in MONITORED_FORMS}
        data = self.get_submissions(company.sec_cik)
        recent = data.get("filings", {}).get("recent", {})
        forms_list = recent.get("form", [])
        accession_numbers = recent.get("accessionNumber", [])
        filing_dates = recent.get("filingDate", [])
        report_dates = recent.get("reportDate", [])
        items_list = recent.get("items", [])
        primary_documents = recent.get("primaryDocument", [])
        primary_doc_descriptions = recent.get("primaryDocDescription", [])

        cik_no_leading_zeros = str(int(company.sec_cik))
        filings: list[RawFiling] = []

        for i, form in enumerate(forms_list):
            if form not in wanted_forms:
                continue

            accession = accession_numbers[i]
            accession_no_dashes = accession.replace("-", "")
            filed_date = _parse_date(filing_dates[i])
            period_end = _parse_optional_date(report_dates[i] if i < len(report_dates) else "")
            items = _parse_items(items_list[i] if i < len(items_list) else "")
            doc = primary_documents[i] if i < len(primary_documents) else ""
            title = primary_doc_descriptions[i] if i < len(primary_doc_descriptions) else form
            url = f"https://www.sec.gov/Archives/edgar/data/{cik_no_leading_zeros}/{accession_no_dashes}/{doc}"

            is_earnings_related = True
            reasons: list[str] = []
            if form in _CURRENT_REPORT_FORMS:
                is_earnings_related, reasons = classify_current_report(title, items)

            filings.append(
                RawFiling(
                    ticker=company.ticker,
                    source="sec",
                    form_type=form,
                    title=title,
                    url=url,
                    accession_number=accession,
                    filing_date=filed_date,
                    period_end_date=period_end,
                    items=items,
                    is_earnings_related=is_earnings_related,
                    classification_reasons=reasons,
                )
            )
        return filings

    def get_filing_exhibits(self, company: Company, filing: RawFiling) -> list[RawFiling]:
        """Enumerate Exhibit 99.x documents within an 8-K/6-K's accession, so
        the press release/financial tables furnished with it are collected
        as their own candidate documents. Only called for filings likely to
        be earnings-related, to avoid an extra request per routine 8-K.
        """
        if not company.sec_cik or not filing.accession_number:
            return []

        cik_no_leading_zeros = str(int(company.sec_cik))
        accession_no_dashes = filing.accession_number.replace("-", "")
        index_url = FILING_INDEX_URL.format(cik=cik_no_leading_zeros, accession_no_dashes=accession_no_dashes)

        try:
            index = self.http.get(index_url).json()
        except httpx.HTTPError as exc:
            logger.warning("failed to fetch filing index for %s: %s", filing.accession_number, exc)
            return []

        items = index.get("directory", {}).get("item", [])
        primary_doc_name = filing.url.rsplit("/", 1)[-1]

        exhibits: list[RawFiling] = []
        for item in items:
            name = item.get("name", "")
            item_type = item.get("type", "")
            if not name or name == primary_doc_name:
                continue
            if not (is_exhibit_99_filename(name) or is_exhibit_99_filename(item_type)):
                continue

            doc_url = f"https://www.sec.gov/Archives/edgar/data/{cik_no_leading_zeros}/{accession_no_dashes}/{name}"
            exhibits.append(
                RawFiling(
                    ticker=company.ticker,
                    source="sec",
                    form_type=filing.form_type,
                    title=item_type or name,
                    url=doc_url,
                    accession_number=filing.accession_number,
                    filing_date=filing.filing_date,
                    period_end_date=filing.period_end_date,
                    items=filing.items,
                    is_earnings_related=False,  # confirmed once content is fetched
                    classification_reasons=["candidate Exhibit 99.x from filing index"],
                    exhibit_of=filing.accession_number,
                )
            )
        return exhibits

    def close(self) -> None:
        self.http.close()


def _parse_date(value: str) -> date:
    return datetime.strptime(value, "%Y-%m-%d").date()


def _parse_optional_date(value: str) -> Optional[date]:
    if not value:
        return None
    try:
        return _parse_date(value)
    except ValueError:
        return None


def _parse_items(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]
