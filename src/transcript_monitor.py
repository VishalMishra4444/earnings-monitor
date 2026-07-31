"""Detects earnings-call transcript availability for an issuer.

Transcripts are not filed with regulators, so this reuses the IR-page scan
(most issuers post "Q# FY#### Earnings Call Transcript" links alongside
their press release) rather than a dedicated feed. When a matching link is
found for an already-open earnings event, it is attached to that event
rather than spawning a new one.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from src.document_parser import parse_html
from src.filing_classifier import extract_fiscal_period_label
from src.ir_monitor import IrMonitor
from src.models import EarningsEvent, Filing, FilingType, Issuer

logger = logging.getLogger(__name__)

_TRANSCRIPT_KEYWORDS = ("transcript", "conference call replay", "earnings call")


class TranscriptMonitor:
    def __init__(self, ir_monitor: IrMonitor) -> None:
        self._ir_monitor = ir_monitor

    def find_transcript(self, issuer: Issuer, event: EarningsEvent) -> Filing | None:
        if not issuer.ir_url:
            return None

        response = self._ir_monitor.fetch_page(issuer.ir_url)
        parsed = parse_html(response.text, base_url=issuer.ir_url)

        fallback_filed_at = event.filings[0].filed_at if event.filings else datetime.now(timezone.utc)

        for link in parsed.links:
            lowered = link.text.lower()
            if not any(keyword in lowered for keyword in _TRANSCRIPT_KEYWORDS):
                continue
            period_label = extract_fiscal_period_label(link.text)
            if period_label is not None and period_label != event.fiscal_period_label:
                continue
            return Filing(
                issuer_id=issuer.canonical_issuer_id,
                source="ir_page",
                filing_type=FilingType.TRANSCRIPT,
                title=link.text,
                url=link.url,
                filed_at=fallback_filed_at,
                fiscal_period_label=event.fiscal_period_label,
            )
        return None
