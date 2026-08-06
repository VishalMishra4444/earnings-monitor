"""Client for companies with no SEC nexus: scrapes SEDAR+/statutory-filings
pages and official investor-relations pages directly.

There is no unified API across foreign regulators the way EDGAR provides
one for the US, so this client is deliberately generic: it fetches a
company's configured filings_url and/or ir_url, extracts links, and keeps
only ones that look earnings-related. Every link is a candidate RawFiling;
caller-side deduplication (by URL/content hash in db.py) prevents re-
processing the same document on every 15-minute check.
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Optional

import httpx

from src.classify import is_relevant_foreign_filing
from src.config import Company
from src.fetching import ThrottledClient, parse_html
from src.sec_client import RawFiling

logger = logging.getLogger(__name__)


class ForeignClient:
    def __init__(
        self,
        user_agent: str,
        requests_per_second: float = 1.0,
        timeout_seconds: float = 30.0,
        max_retries: int = 5,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self.http = ThrottledClient(
            user_agent, requests_per_second, timeout_seconds, max_retries, client=client
        )

    def _scan_page(self, company: Company, url: str) -> list[RawFiling]:
        try:
            response = self.http.get(url)
        except httpx.HTTPError as exc:
            logger.warning("failed to fetch %s for %s: %s", url, company.ticker, exc)
            return []

        parsed = parse_html(response.text, base_url=url)
        today = date.today()

        results: list[RawFiling] = []
        for link in parsed.links:
            if not link.text or not is_relevant_foreign_filing(link.text):
                continue
            results.append(
                RawFiling(
                    ticker=company.ticker,
                    source="foreign",
                    form_type="STATUTORY_FILING",
                    title=link.text,
                    url=link.url,
                    filing_date=today,
                    period_end_date=None,
                    is_earnings_related=True,
                )
            )
        return results

    def get_recent_filings(self, company: Company) -> list[RawFiling]:
        """Scan the company's statutory-filings page and IR page for links
        that look like earnings-related documents. Both are official
        sources per the monitoring requirements (SEDAR+/statutory filings,
        official IR pages, official press releases)."""
        filings: list[RawFiling] = []
        if company.filings_url:
            filings.extend(self._scan_page(company, company.filings_url))
        if company.ir_url and company.ir_url != company.filings_url:
            filings.extend(self._scan_page(company, company.ir_url))
        return filings

    def close(self) -> None:
        self.http.close()
