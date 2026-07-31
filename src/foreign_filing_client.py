"""Client for foreign (non-SEC) issuer filings, e.g. SEDAR+ and other
regulator/exchange statutory-filing pages.

There is no single unified API across foreign regulators the way EDGAR
provides one for the US, so this client is deliberately generic: it fetches
an issuer's configured `filings_url`, extracts document links, and applies
the same throttle/retry policy as `sec_client`. Per-issuer scraping quirks
should be handled by adding a small override table here rather than a new
client per issuer.
"""
from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone
from typing import Optional

import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from src.document_parser import parse_html
from src.filing_classifier import classify_text
from src.models import Filing, Issuer
from src.sec_client import RequestThrottler, is_retryable_http_error

logger = logging.getLogger(__name__)

_RELEVANT_KEYWORDS = (
    "annual",
    "interim",
    "quarterly",
    "financial statement",
    "md&a",
    "management's discussion",
    "material change",
    "earnings",
    "results",
    "press release",
)


class ForeignFilingClient:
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

    def get_recent_filings(self, issuer: Issuer) -> list[Filing]:
        """Discover candidate new filings from the issuer's statutory filings page.

        Returns Filing objects for every link on the page whose anchor text
        matches a filing-relevant keyword. Callers (state_manager /
        period_matcher) are responsible for deduplication against
        previously-seen filings.
        """
        if not issuer.filings_url:
            logger.debug("issuer %s has no filings_url configured", issuer.canonical_issuer_id)
            return []

        response = self._get(issuer.filings_url)
        parsed = parse_html(response.text, base_url=issuer.filings_url)

        now = datetime.now(timezone.utc)
        filings: list[Filing] = []
        for link in parsed.links:
            lowered = link.text.lower()
            if not any(keyword in lowered for keyword in _RELEVANT_KEYWORDS):
                continue
            filings.append(
                Filing(
                    issuer_id=issuer.canonical_issuer_id,
                    source="foreign_regulator",
                    filing_type=classify_text(link.text),
                    title=link.text,
                    url=link.url,
                    filed_at=now,
                    content_hash=hashlib.sha256(link.url.encode()).hexdigest(),
                )
            )
        return filings

    def close(self) -> None:
        self._client.close()
