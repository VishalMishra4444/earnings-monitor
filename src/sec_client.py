"""Client for the SEC EDGAR submissions and full-text search APIs.

Covers domestic issuers and SEC-registered foreign private issuers alike;
`foreign_filing_client.py` handles issuers with no SEC nexus at all.

SEC's fair-access policy requires a descriptive User-Agent with a working
contact email on every request, and recommends staying under ~10 requests/
second. We throttle well below that and retry with exponential backoff on
transient failures (429/5xx/timeouts).
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any, Optional

import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from src.models import Filing, FilingType, Issuer

logger = logging.getLogger(__name__)

SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
FULL_TEXT_SEARCH_URL = "https://efts.sec.gov/LATEST/search-index?q={query}&forms={forms}"

_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


def is_retryable_http_error(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in _RETRYABLE_STATUS_CODES
    return False


class RequestThrottler:
    """Simple fixed-interval throttle (token-bucket-of-one)."""

    def __init__(self, requests_per_second: float) -> None:
        self._min_interval = 1.0 / requests_per_second if requests_per_second > 0 else 0.0
        self._last_request_at: float = 0.0

    def wait(self) -> None:
        if self._min_interval <= 0:
            return
        elapsed = time.monotonic() - self._last_request_at
        remaining = self._min_interval - elapsed
        if remaining > 0:
            time.sleep(remaining)
        self._last_request_at = time.monotonic()


class SecClient:
    def __init__(
        self,
        user_agent: str,
        requests_per_second: float = 4.0,
        timeout_seconds: float = 30.0,
        max_retries: int = 5,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self._headers = {"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"}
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

    def get_submissions(self, cik: str) -> dict[str, Any]:
        """Fetch the full filing history/metadata for a CIK from EDGAR."""
        response = self._get(SUBMISSIONS_URL.format(cik=cik.zfill(10)))
        return response.json()

    def get_recent_filings(self, issuer: Issuer, forms: Optional[list[str]] = None) -> list[Filing]:
        """Return recent filings for an issuer, optionally filtered by form type."""
        if not issuer.sec_cik:
            logger.debug("issuer %s has no SEC CIK; skipping SEC lookup", issuer.canonical_issuer_id)
            return []

        data = self.get_submissions(issuer.sec_cik)
        recent = data.get("filings", {}).get("recent", {})
        forms_list = recent.get("form", [])
        accession_numbers = recent.get("accessionNumber", [])
        filing_dates = recent.get("filingDate", [])
        primary_documents = recent.get("primaryDocument", [])
        primary_doc_descriptions = recent.get("primaryDocDescription", [])

        wanted_forms = set(forms or issuer.expected_forms or [])
        filings: list[Filing] = []
        cik_no_leading_zeros = str(int(issuer.sec_cik))

        for i, form in enumerate(forms_list):
            if wanted_forms and form not in wanted_forms:
                continue
            accession = accession_numbers[i]
            accession_no_dashes = accession.replace("-", "")
            filed_date = filing_dates[i]
            doc = primary_documents[i] if i < len(primary_documents) else ""
            url = (
                f"https://www.sec.gov/Archives/edgar/data/{cik_no_leading_zeros}/"
                f"{accession_no_dashes}/{doc}"
            )
            filings.append(
                Filing(
                    issuer_id=issuer.canonical_issuer_id,
                    source="sec",
                    filing_type=_map_form_to_filing_type(form),
                    title=primary_doc_descriptions[i] if i < len(primary_doc_descriptions) else form,
                    url=url,
                    filed_at=datetime.strptime(filed_date, "%Y-%m-%d").replace(tzinfo=timezone.utc),
                    accession_number=accession,
                )
            )
        return filings

    def close(self) -> None:
        self._client.close()


def _map_form_to_filing_type(form: str) -> FilingType:
    mapping = {
        "10-K": FilingType.FORM_10K,
        "10-K/A": FilingType.FORM_10K,
        "10-Q": FilingType.FORM_10Q,
        "10-Q/A": FilingType.FORM_10Q,
        "8-K": FilingType.FORM_8K,
        "8-K/A": FilingType.FORM_8K,
        "6-K": FilingType.FORM_6K,
        "40-F": FilingType.FORM_40F,
        "20-F": FilingType.FORM_20F,
    }
    return mapping.get(form, FilingType.OTHER)
