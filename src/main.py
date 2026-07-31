"""CLI entrypoint that orchestrates the full earnings-monitoring pipeline.

Usage:
    python -m src.main run [--dry-run]

Designed to be invoked on a schedule (see .github/workflows/) rather than
run continuously: each invocation checks all monitored issuers once, sends
any newly-ready reports, and exits.
"""
from __future__ import annotations

import argparse
import logging
import logging.handlers
import sys
from pathlib import Path
from typing import Optional

import httpx

from src.configuration import Settings, get_settings
from src.document_parser import ParsedDocument, parse_document
from src.foreign_filing_client import ForeignFilingClient
from src.ir_monitor import IrMonitor
from src.issuer_registry import IssuerRegistry
from src.models import EarningsEvent, EarningsEventStatus, Filing, Issuer, IssuerType
from src.notification_service import NotificationService
from src.period_matcher import group_filings_into_events, merge_into_state
from src.report_generator import AnthropicLlmClient, LlmClient, ReportGenerator
from src.report_validator import ReportValidator
from src.sec_client import SecClient
from src.state_manager import SqliteStateStore, StateStore
from src.transcript_monitor import TranscriptMonitor

logger = logging.getLogger("earnings_monitor")


def configure_logging(settings: Settings) -> None:
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    level = getattr(logging, settings.log_level.upper(), logging.INFO)

    formatter = logging.Formatter(
        fmt='{"timestamp": "%(asctime)s", "level": "%(levelname)s", '
        '"logger": "%(name)s", "message": "%(message)s"}'
    )

    root = logging.getLogger()
    root.setLevel(level)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    root.addHandler(stream_handler)

    file_handler = logging.handlers.RotatingFileHandler(
        settings.log_dir / "earnings_monitor.log", maxBytes=5_000_000, backupCount=5
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)


def fetch_source_documents(http_client: httpx.Client, filings: list[Filing]) -> dict[str, ParsedDocument]:
    documents: dict[str, ParsedDocument] = {}
    for filing in filings:
        try:
            response = http_client.get(filing.url, timeout=30)
            response.raise_for_status()
            content_type = response.headers.get("content-type", "")
            documents[filing.url] = parse_document(response.content, content_type, base_url=filing.url)
        except httpx.HTTPError as exc:
            logger.warning("failed to fetch source document %s: %s", filing.url, exc)
    return documents


def collect_filings_for_issuer(
    issuer: Issuer,
    sec_client: SecClient,
    foreign_client: ForeignFilingClient,
    ir_monitor: IrMonitor,
) -> list[Filing]:
    filings: list[Filing] = []

    if issuer.sec_cik and issuer.issuer_type in (IssuerType.DOMESTIC, IssuerType.FOREIGN_PRIVATE_ISSUER):
        try:
            filings.extend(sec_client.get_recent_filings(issuer))
        except httpx.HTTPError as exc:
            logger.error("SEC lookup failed for %s: %s", issuer.canonical_issuer_id, exc)

    if issuer.issuer_type == IssuerType.FOREIGN_NON_SEC and issuer.filings_url:
        try:
            filings.extend(foreign_client.get_recent_filings(issuer))
        except httpx.HTTPError as exc:
            logger.error("foreign filings lookup failed for %s: %s", issuer.canonical_issuer_id, exc)

    if issuer.ir_url:
        try:
            filings.extend(ir_monitor.find_earnings_announcements(issuer))
        except httpx.HTTPError as exc:
            logger.error("IR monitor lookup failed for %s: %s", issuer.canonical_issuer_id, exc)

    return filings


def process_event(
    issuer: Issuer,
    event: EarningsEvent,
    http_client: httpx.Client,
    transcript_monitor: TranscriptMonitor,
    generator: ReportGenerator,
    validator: ReportValidator,
    notifier: NotificationService,
    store: StateStore,
    recipients: list[str],
) -> None:
    transcript = transcript_monitor.find_transcript(issuer, event)
    if transcript is not None:
        event.filings.append(transcript)

    source_documents = fetch_source_documents(http_client, event.filings)

    generator.generate(issuer, event, source_documents)
    event.status = EarningsEventStatus.REPORT_DRAFTED
    store.upsert_event(event)

    validation_result = validator.validate(event, source_documents)
    if not validation_result.passed:
        event.status = EarningsEventStatus.FAILED
        store.upsert_event(event)
        logger.error(
            "report for %s %s failed validation: %s",
            issuer.canonical_issuer_id,
            event.fiscal_period_label,
            [issue.model_dump() for issue in validation_result.issues],
        )
        return

    event.status = EarningsEventStatus.REPORT_VALIDATED
    store.upsert_event(event)

    notifier.send_report(issuer, event, recipients)
    event.status = EarningsEventStatus.REPORT_SENT
    store.upsert_event(event)
    logger.info("sent report for %s %s", issuer.canonical_issuer_id, event.fiscal_period_label)


def run(settings: Settings, llm_client: Optional[LlmClient] = None) -> None:
    settings.ensure_directories()
    registry = IssuerRegistry.load(settings.config_dir)
    store = SqliteStateStore(settings.database_path)

    sec_client = SecClient(
        user_agent=settings.sec_user_agent,
        requests_per_second=settings.sec_requests_per_second,
        timeout_seconds=settings.http_timeout_seconds,
        max_retries=settings.http_max_retries,
    )
    foreign_client = ForeignFilingClient(
        requests_per_second=settings.ir_requests_per_second,
        timeout_seconds=settings.http_timeout_seconds,
        max_retries=settings.http_max_retries,
        user_agent=settings.sec_user_agent,
    )
    ir_monitor = IrMonitor(
        requests_per_second=settings.ir_requests_per_second,
        timeout_seconds=settings.http_timeout_seconds,
        max_retries=settings.http_max_retries,
        user_agent=settings.sec_user_agent,
    )
    transcript_monitor = TranscriptMonitor(ir_monitor)

    resolved_llm_client = llm_client or AnthropicLlmClient(
        api_key=settings.anthropic_api_key, model=settings.anthropic_model
    )
    generator = ReportGenerator(resolved_llm_client, settings.prompts_dir)
    validator = ReportValidator(resolved_llm_client, settings.prompts_dir)
    notifier = NotificationService(
        smtp_host=settings.smtp_host,
        smtp_port=settings.smtp_port,
        smtp_username=settings.smtp_username,
        smtp_password=settings.smtp_password,
        smtp_use_tls=settings.smtp_use_tls,
        email_from=settings.email_from,
        dry_run=settings.dry_run,
    )

    http_client = httpx.Client(
        timeout=settings.http_timeout_seconds, headers={"User-Agent": settings.sec_user_agent}
    )

    try:
        for issuer in registry.monitored_issuers():
            logger.info("checking issuer %s (%s)", issuer.canonical_issuer_id, issuer.legal_name)
            filings = collect_filings_for_issuer(issuer, sec_client, foreign_client, ir_monitor)

            new_filings = [f for f in filings if not store.has_seen_filing(f.dedupe_key())]
            for filing in new_filings:
                store.record_filing_seen(filing)

            if not new_filings:
                continue

            grouped_events = group_filings_into_events(issuer.canonical_issuer_id, new_filings)
            changed_events = merge_into_state(store, grouped_events)

            for event in changed_events:
                if event.status == EarningsEventStatus.REPORT_SENT:
                    continue
                try:
                    process_event(
                        issuer,
                        event,
                        http_client,
                        transcript_monitor,
                        generator,
                        validator,
                        notifier,
                        store,
                        settings.email_recipients,
                    )
                except Exception:
                    logger.exception(
                        "unhandled error processing event %s %s", issuer.canonical_issuer_id, event.fiscal_period_label
                    )
                    event.status = EarningsEventStatus.FAILED
                    store.upsert_event(event)
    finally:
        sec_client.close()
        foreign_client.close()
        ir_monitor.close()
        http_client.close()
        store.close()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="earnings-monitor")
    subparsers = parser.add_subparsers(dest="command", required=True)
    run_parser = subparsers.add_parser("run", help="Check all monitored issuers once and send any new reports.")
    run_parser.add_argument("--dry-run", action="store_true", help="Generate reports but do not send email.")

    args = parser.parse_args(argv)
    settings = get_settings()
    if args.command == "run" and args.dry_run:
        settings.dry_run = True

    configure_logging(settings)

    if args.command == "run":
        run(settings)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
