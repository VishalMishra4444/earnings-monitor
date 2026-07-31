"""Monitors an issuer's official investor-relations page for earnings press
releases that may appear there before (or instead of) a regulator filing.

This is a fallback/supplementary source: SEC EDGAR and SEDAR+/foreign
regulator filings remain the primary, authoritative sources for `Filing`
records. The IR monitor exists because many issuers post an earnings press
release on their own site the same day, sometimes hours before the 8-K/6-K
lands on EDGAR.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from src.document_parser import parse_html
from src.filing_classifier import EARNINGS_KEYWORDS, classify_text
from src.models import Filing, FilingType, Issuer
from src.sec_client import RequestThrottler, is_retryable_http_error

logger = logging.getLogger(__name__)


class IrMonitor:
    def __init__(
        self,
        requests_per_second: float = 1.0,
        timeout_seconds: float = 30.0,
        max_retries: int = 5,
        user_agent: str = "earnings-monitor/1.0",
        client: Optional[httpx.Client] = None,
    ) -> None:
        self._headers = {"User-Agent": user_agent}
        self._throttle = RequestThrottler(requests_per_second)
        self._max_retries = max_retries
        self._client = client or httpx.Client(timeout=timeout_seconds, headers=self._headers)

    def _get(self, url: str) -> httpx.Response:
        @retry(
            stop=stop_after_attempt(self._max_retries),
            wait=wait_exponential(multiplier=1, min=1, max=30),
            retry=retry_if_exception(is_retryable_http_error),
            reraise=True,
        )
        def _do_get() -> httpx.Response:
            self._throttle.wait()
            response = self._client.get(url, headers=self._headers)
            response.raise_for_status()
            return response

        return _do_get()

    def fetch_page(self, url: str) -> httpx.Response:
        """Throttled, retried GET — exposed for callers that need the raw page
        (e.g. `transcript_monitor`) rather than the earnings-announcement view."""
        return self._get(url)

    def find_earnings_announcements(self, issuer: Issuer) -> list[Filing]:
        """Scan the issuer's IR page for links that look like earnings releases."""
        if not issuer.ir_url:
            logger.debug("issuer %s has no ir_url configured", issuer.canonical_issuer_id)
            return []

        response = self._get(issuer.ir_url)
        parsed = parse_html(response.text, base_url=issuer.ir_url)

        now = datetime.now(timezone.utc)
        results: list[Filing] = []
        for link in parsed.links:
            lowered = link.text.lower()
            if not any(keyword in lowered for keyword in EARNINGS_KEYWORDS):
                continue
            filing_type = classify_text(link.text)
            results.append(
                Filing(
                    issuer_id=issuer.canonical_issuer_id,
                    source="ir_page",
                    filing_type=filing_type if filing_type != FilingType.OTHER else FilingType.PRESS_RELEASE,
                    title=link.text,
                    url=link.url,
                    filed_at=now,
                )
            )
        return results

    def close(self) -> None:
        self._client.close()
