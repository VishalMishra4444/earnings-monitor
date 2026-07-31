"""Client for the SEC EDGAR submissions and filing-index APIs.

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
from datetime import date, datetime, timezone
from typing import Any, Optional

import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from src.filing_classifier import classify_eight_k, is_exhibit_99_filename
from src.models import Filing, FilingType, Issuer

logger = logging.getLogger(__name__)

SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
FILING_INDEX_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{accession_no_dashes}/index.json"


_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}

# The fixed set of forms this application monitors for every SEC filer,
# regardless of what an individual issuer's Phase-1 `expected_forms` says.
# Amendments of any of these ("/A" suffix) are monitored too, since an
# amendment must update an existing event rather than being missed.
MONITORED_FORMS = ("8-K", "10-Q", "10-K", "6-K", "20-F", "40-F")

_FORM_TO_FILING_TYPE = {
    "10-K": FilingType.FORM_10K,
    "10-Q": FilingType.FORM_10Q,
    "8-K": FilingType.FORM_8K,
    "6-K": FilingType.FORM_6K,
    "40-F": FilingType.FORM_40F,
    "20-F": FilingType.FORM_20F,
}

_EIGHT_K_LIKE_FORMS = frozenset({"8-K", "8-K/A", "6-K", "6-K/A"})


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

    def get_recent_filings(self, issuer: Issuer, forms: Optional[tuple[str, ...]] = None) -> list[Filing]:
        """Return recent filings for an issuer among the monitored forms
        (8-K, 10-Q, 10-K, 6-K, 20-F, 40-F, and their amendments), each
        annotated with EDGAR's own `reportDate` (period end) and, for
        8-K/6-K filings, the checked Item numbers -- no content parsing
        required for either signal.

        An 8-K/6-K is marked `is_earnings_related` only when Item 2.02 is
        present or the title itself indicates results of operations; a
        title-only or item-only 8-K about an unrelated matter is left
        `is_earnings_related=False` and excluded from earnings-event
        matching by callers. Exhibit-based classification (Exhibit 99.1
        content) happens separately in `get_filing_exhibits`, since it
        requires fetching the exhibit document itself.
        """
        if not issuer.sec_cik:
            logger.debug("issuer %s has no SEC CIK; skipping SEC lookup", issuer.canonical_issuer_id)
            return []

        base_forms = forms or MONITORED_FORMS
        wanted_forms = set(base_forms) | {f"{form}/A" for form in base_forms}

        data = self.get_submissions(issuer.sec_cik)
        recent = data.get("filings", {}).get("recent", {})
        forms_list = recent.get("form", [])
        accession_numbers = recent.get("accessionNumber", [])
        filing_dates = recent.get("filingDate", [])
        report_dates = recent.get("reportDate", [])
        items_list = recent.get("items", [])
        primary_documents = recent.get("primaryDocument", [])
        primary_doc_descriptions = recent.get("primaryDocDescription", [])

        filings: list[Filing] = []
        cik_no_leading_zeros = str(int(issuer.sec_cik))

        for i, form in enumerate(forms_list):
            if form not in wanted_forms:
                continue

            accession = accession_numbers[i]
            accession_no_dashes = accession.replace("-", "")
            filed_date = datetime.strptime(filing_dates[i], "%Y-%m-%d").date()
            report_date_raw = report_dates[i] if i < len(report_dates) else ""
            report_date = _parse_optional_date(report_date_raw)
            items = _parse_items(items_list[i] if i < len(items_list) else "")
            doc = primary_documents[i] if i < len(primary_documents) else ""
            title = primary_doc_descriptions[i] if i < len(primary_doc_descriptions) else form
            url = (
                f"https://www.sec.gov/Archives/edgar/data/{cik_no_leading_zeros}/"
                f"{accession_no_dashes}/{doc}"
            )

            filing_type = _map_form_to_filing_type(form)
            is_earnings_related = True
            classification_reasons: list[str] = []
            if form in _EIGHT_K_LIKE_FORMS:
                is_earnings_related, classification_reasons = classify_eight_k(title, items)

            filings.append(
                Filing(
                    issuer_id=issuer.canonical_issuer_id,
                    source="sec",
                    filing_type=filing_type,
                    filing_form=form,
                    title=title,
                    url=url,
                    document_id=f"{accession}:{doc}",
                    accession_number=accession,
                    items=items,
                    filing_date=filed_date,
                    filed_at=datetime.combine(filed_date, datetime.min.time(), tzinfo=timezone.utc),
                    event_date=filed_date,
                    fiscal_period_end=report_date,
                    is_earnings_related=is_earnings_related,
                    classification_reasons=classification_reasons,
                )
            )
        return filings

    def get_filing_exhibits(self, issuer: Issuer, filing: Filing) -> list[Filing]:
        """Enumerate additional documents (exhibits) within an 8-K/6-K's
        accession, so Exhibit 99.1-style press releases/financial tables are
        collected as their own source documents. Only called for filings
        likely to be earnings-related, to avoid an extra request per
        routine 8-K.
        """
        if not issuer.sec_cik or not filing.accession_number:
            return []

        cik_no_leading_zeros = str(int(issuer.sec_cik))
        accession_no_dashes = filing.accession_number.replace("-", "")
        index_url = FILING_INDEX_URL.format(cik=cik_no_leading_zeros, accession_no_dashes=accession_no_dashes)

        try:
            response = self._get(index_url)
            index = response.json()
        except httpx.HTTPError as exc:
            logger.warning("failed to fetch filing index for %s: %s", filing.accession_number, exc)
            return []

        items = index.get("directory", {}).get("item", [])
        primary_doc_name = filing.url.rsplit("/", 1)[-1]

        exhibits: list[Filing] = []
        for item in items:
            name = item.get("name", "")
            item_type = item.get("type", "")
            if not name or name == primary_doc_name:
                continue
            if not (is_exhibit_99_filename(name) or is_exhibit_99_filename(item_type)):
                continue

            doc_url = f"https://www.sec.gov/Archives/edgar/data/{cik_no_leading_zeros}/{accession_no_dashes}/{name}"
            exhibits.append(
                Filing(
                    issuer_id=issuer.canonical_issuer_id,
                    source="sec",
                    filing_type=FilingType.PRESS_RELEASE,
                    filing_form=filing.filing_form,
                    title=item_type or name,
                    url=doc_url,
                    document_id=f"{filing.accession_number}:{name}",
                    accession_number=filing.accession_number,
                    items=filing.items,
                    filing_date=filing.filing_date,
                    filed_at=filing.filed_at,
                    event_date=filing.event_date,
                    fiscal_period_end=filing.fiscal_period_end,
                    is_earnings_related=False,  # confirmed once content is fetched and checked
                    classification_reasons=["candidate Exhibit 99.x from filing index"],
                )
            )
        return exhibits

    def close(self) -> None:
        self._client.close()


def _parse_optional_date(value: str) -> Optional[date]:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None


def _parse_items(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


def _map_form_to_filing_type(form: str) -> FilingType:
    base_form = form[:-2] if form.upper().endswith("/A") else form
    return _FORM_TO_FILING_TYPE.get(base_form, FilingType.OTHER)
