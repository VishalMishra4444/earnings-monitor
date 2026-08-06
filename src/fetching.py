"""Shared HTTP plumbing: request throttling, retry with exponential backoff,
response caching, and HTML/PDF text extraction with SHA-256 hashing.

Used by both sec_client.py and foreign_client.py so every outbound request
in the application goes through the same reliability policy.
"""
from __future__ import annotations

import hashlib
import io
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup
from pypdf import PdfReader
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


def is_retryable_http_error(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in _RETRYABLE_STATUS_CODES
    return False


class RequestThrottler:
    """Fixed-interval throttle (token-bucket-of-one) so we never exceed a
    source's fair-access rate limit."""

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


class ThrottledClient:
    """A throttled, retrying HTTP GET client shared by all source clients."""

    def __init__(
        self,
        user_agent: str,
        requests_per_second: float,
        timeout_seconds: float = 30.0,
        max_retries: int = 5,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self._headers = {"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"}
        self._throttle = RequestThrottler(requests_per_second)
        self._max_retries = max_retries
        self._client = client or httpx.Client(timeout=timeout_seconds, headers=self._headers)

    def get(self, url: str) -> httpx.Response:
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

    def close(self) -> None:
        self._client.close()


@dataclass
class ParsedLink:
    text: str
    url: str


@dataclass
class ParsedDocument:
    text: str
    links: list[ParsedLink] = field(default_factory=list)
    sha256_hash: str = ""


class MalformedDocumentError(ValueError):
    """Raised when fetched content fails basic integrity checks."""


def _validate_content(content: bytes, content_type: str) -> None:
    if not content:
        raise MalformedDocumentError("document content is empty")
    if "pdf" in content_type.lower() and not content.lstrip()[:5].startswith(b"%PDF-"):
        raise MalformedDocumentError("content-type indicates PDF but content lacks a PDF header")


def parse_html(content: str | bytes, base_url: str = "") -> ParsedDocument:
    soup = BeautifulSoup(content, "lxml")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = " ".join(soup.get_text(separator=" ").split())
    links = [
        ParsedLink(text=" ".join(a.get_text(separator=" ").split()), url=urljoin(base_url, a["href"]))
        for a in soup.find_all("a", href=True)
    ]
    return ParsedDocument(text=text, links=links)


def parse_pdf(content: bytes) -> ParsedDocument:
    reader = PdfReader(io.BytesIO(content))
    pages_text = [page.extract_text() or "" for page in reader.pages]
    return ParsedDocument(text=" ".join(" ".join(pages_text).split()))


def parse_document(content: bytes, content_type: str, base_url: str = "") -> ParsedDocument:
    _validate_content(content, content_type)
    try:
        parsed = parse_pdf(content) if "pdf" in content_type.lower() else parse_html(content, base_url=base_url)
    except MalformedDocumentError:
        raise
    except Exception as exc:  # noqa: BLE001 - any parser failure means "can't use this document"
        raise MalformedDocumentError(f"failed to parse document: {exc}") from exc
    parsed.sha256_hash = hashlib.sha256(content).hexdigest()
    return parsed


def fetch_and_parse(
    client: ThrottledClient, url: str, cache_dir: Path
) -> Optional[ParsedDocument]:
    """Fetch a source document, cache it locally by content hash, and parse
    it. Returns None (after logging) on network failure or malformed
    content so callers can skip this document and retry on the next check
    rather than crashing the whole run.
    """
    try:
        response = client.get(url)
    except httpx.HTTPError as exc:
        logger.warning("failed to fetch %s: %s", url, exc)
        return None

    content = response.content
    content_type = response.headers.get("content-type", "")

    try:
        parsed = parse_document(content, content_type, base_url=url)
    except MalformedDocumentError as exc:
        logger.warning("malformed document at %s: %s", url, exc)
        return None

    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / f"{parsed.sha256_hash}.bin"
    if not cache_path.exists():
        cache_path.write_bytes(content)

    return parsed
