"""Renders the twice-daily digest email (HTML + plain text) from a list of
already-generated `EarningsEvent`s.

This is the one place email content is composed. It never talks to the
database or SMTP: `main.maybe_send_digest` gathers the events (queried by
`delivery_status`), passes them here, and only sends/marks-delivered once it
has a `DigestContent` in hand. No email is ever rendered until digest time,
and no rendered email is ever persisted -- the AI summary itself already
lives on the event (`report_generator` wrote it there when the report was
generated); this module only formats what's already there.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import markdown as _markdown

from src.models import DeliveryStatus, EarningsEvent, Issuer

NO_UPDATES_SUBJECT = "Earnings Monitor Digest – No New Updates"
NO_UPDATES_BODY = (
    "No monitored companies reported new earnings-related developments since the previous digest."
)


@dataclass(frozen=True)
class DigestContent:
    subject: str
    text_body: str
    html_body: str


def _event_type_label(event: EarningsEvent) -> str:
    if event.delivery_status == DeliveryStatus.CORRECTED:
        return "Correction"
    if event.full_report_markdown:
        return "Full Earnings Report"
    if event.flash_report_markdown:
        return "Earnings Flash"
    return "Filing Alert"


def _filing_links(event: EarningsEvent) -> list[tuple[str, str]]:
    return [(f.filing_type.value, f.url) for f in event.filings]


def build_no_updates_digest(now: datetime) -> DigestContent:
    date_label = now.strftime("%B %d, %Y")
    text_body = f"Earnings Monitor Digest – {date_label}\n\n{NO_UPDATES_BODY}\n"
    html_body = (
        f"<h1>Earnings Monitor Digest</h1><p>{date_label}</p>"
        f"<p>{NO_UPDATES_BODY}</p>"
    )
    return DigestContent(subject=NO_UPDATES_SUBJECT, text_body=text_body, html_body=html_body)


def build_digest(
    monitored_issuers: list[Issuer],
    events_with_issuer: list[tuple[Issuer, EarningsEvent]],
    now: datetime,
) -> DigestContent:
    """Build the digest for a slot that has at least one event to report.

    `monitored_issuers` is the full watchlist (used only to compute the
    "companies with no updates" summary line); `events_with_issuer` is what
    actually gets a per-company section, one per event.
    """
    date_label = now.strftime("%B %d, %Y")
    subject = f"Earnings Monitor Digest – {date_label}"

    updated_issuer_ids = {issuer.canonical_issuer_id for issuer, _ in events_with_issuer}
    companies_with_updates = sorted(
        {f"{issuer.legal_name} ({issuer.primary_ticker})" for issuer, _ in events_with_issuer}
    )
    companies_without_updates = sorted(
        f"{issuer.legal_name} ({issuer.primary_ticker})"
        for issuer in monitored_issuers
        if issuer.canonical_issuer_id not in updated_issuer_ids
    )

    text_lines = [f"Earnings Monitor Digest – {date_label}", ""]
    text_lines.append(f"Companies with updates ({len(companies_with_updates)}):")
    text_lines.extend(f"  - {name}" for name in companies_with_updates)
    text_lines.append("")
    text_lines.append(f"Companies with no updates ({len(companies_without_updates)}):")
    text_lines.extend(f"  - {name}" for name in companies_without_updates)
    text_lines.append("")
    text_lines.append("=" * 72)

    html_parts = [
        f"<h1>Earnings Monitor Digest</h1><p>{date_label}</p>",
        "<h2>Summary</h2>",
        f"<p><strong>Companies with updates ({len(companies_with_updates)}):</strong> "
        + ", ".join(companies_with_updates) + "</p>",
        f"<p><strong>Companies with no updates ({len(companies_without_updates)}):</strong> "
        + (", ".join(companies_without_updates) or "none") + "</p>",
        "<hr>",
    ]

    for issuer, event in events_with_issuer:
        event_type = _event_type_label(event)
        links = _filing_links(event)
        summary_markdown = event.ai_summary_markdown()

        text_lines.append(f"\n{issuer.legal_name} ({issuer.primary_ticker})")
        text_lines.append(f"Event type: {event_type}  |  Fiscal period: {event.fiscal_period_label}")
        if event.correction_notes:
            text_lines.append(f"Correction note: {event.correction_notes[-1]}")
        text_lines.append("-" * 72)
        text_lines.append(summary_markdown)
        if links:
            text_lines.append("\nFilings:")
            text_lines.extend(f"  - {kind}: {url}" for kind, url in links)
        text_lines.append("=" * 72)

        html_parts.append("<section>")
        html_parts.append(f"<h2>{issuer.legal_name} ({issuer.primary_ticker})</h2>")
        html_parts.append(
            f"<p><strong>Event type:</strong> {event_type} &nbsp;|&nbsp; "
            f"<strong>Fiscal period:</strong> {event.fiscal_period_label}</p>"
        )
        if event.correction_notes:
            html_parts.append(f"<p><strong>Correction note:</strong> {event.correction_notes[-1]}</p>")
        html_parts.append(_markdown.markdown(summary_markdown, extensions=["tables"]))
        if links:
            html_parts.append("<p><strong>Filings:</strong></p><ul>")
            html_parts.extend(f'<li><a href="{url}">{kind}</a></li>' for kind, url in links)
            html_parts.append("</ul>")
        html_parts.append("</section><hr>")

    return DigestContent(
        subject=subject,
        text_body="\n".join(text_lines),
        html_body="\n".join(html_parts),
    )
