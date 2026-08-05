"""CLI entrypoint that orchestrates the full earnings-monitoring pipeline.

Usage:
    python -m src.main validate-tickers
    python -m src.main check [--ticker TICKER] [--issuer-id ISSUER_ID] [--dry-run] [--force]
    python -m src.main replay --ticker TICKER --accession ACCESSION_NUMBER
    python -m src.main regenerate --event-id EVENT_ID
    python -m src.main list-pending
    python -m src.main health-check
    python -m src.main send-digest [--force] [--dry-run]
    python -m src.main send-test-email

Designed to be invoked frequently (e.g. every 15 minutes via GitHub Actions
cron): `check` without --ticker/--issuer-id is gated by `scheduler.is_due`
so the *business* polling cadence (15 min during US reporting hours, hourly
otherwise) is correct even though the *trigger* cadence is fixed. Targeted
invocations (--ticker/--issuer-id, replay, regenerate) always run
immediately, bypassing the schedule gate.

Notifications are never emailed immediately: generating a report only marks
its event `READY_FOR_DIGEST` (see `models.DeliveryStatus`). `check` (every
invocation, regardless of the polling-cadence gate above) then checks
whether a 6:00am/6:00pm America/New_York digest slot is due and, if so,
builds one combined digest email straight from those events -- or a "No New
Updates" email if none are pending -- and only marks them `DELIVERED` once
the send actually succeeds. `send-digest` sends/evaluates that same digest
on demand.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import logging
import logging.handlers
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import httpx

from src import digest_builder, scheduler
from src.configuration import Settings, get_settings
from src.document_parser import MalformedDocumentError, ParsedDocument, parse_document
from src.filing_classifier import is_exhibit_99_earnings_content, is_exhibit_99_filename
from src.foreign_filing_client import ForeignFilingClient
from src.ir_monitor import IrMonitor
from src.issuer_registry import IssuerRegistry
from src.models import (
    DeliveryStatus,
    EarningsEvent,
    EarningsEventStatus,
    Filing,
    FilingType,
    Issuer,
)
from src.notification_service import NotificationService
from src.period_matcher import (
    derive_pregeneration_status,
    filings_differ_materially,
    find_amended_filing,
    group_filings_into_events,
    merge_into_state,
)
from src.report_generator import AnthropicLlmClient, LlmClient, ReportGenerator, choose_report_kind
from src.report_validator import ReportValidator
from src.sec_client import SecClient
from src.state_manager import (
    GLOBAL_SCHEDULER_ISSUER_ID,
    GLOBAL_SCHEDULER_SOURCE,
    SqliteStateStore,
    StateStore,
)
from src.transcript_monitor import TranscriptMonitor

logger = logging.getLogger("earnings_monitor")

# How long a fully-sent event sits open (in case a late transcript or
# amendment arrives) before `check` closes it out automatically.
CLOSE_AFTER = timedelta(days=3)

# Source key for the digest-send checkpoint, stored the same way as the
# per-issuer polling checkpoint (see GLOBAL_SCHEDULER_SOURCE).
DIGEST_SOURCE = "digest"

_EIGHT_K_LIKE = frozenset({FilingType.FORM_8K, FilingType.FORM_6K})


def configure_logging(settings: Settings) -> None:
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    level = getattr(logging, settings.log_level.upper(), logging.INFO)

    formatter = logging.Formatter(
        fmt='{"timestamp": "%(asctime)s", "level": "%(levelname)s", '
        '"logger": "%(name)s", "message": "%(message)s"}'
    )

    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    root.addHandler(stream_handler)

    file_handler = logging.handlers.RotatingFileHandler(
        settings.log_dir / "earnings_monitor.log", maxBytes=5_000_000, backupCount=5
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)


@dataclass
class PipelineContext:
    settings: Settings
    registry: IssuerRegistry
    store: StateStore
    sec_client: SecClient
    foreign_client: ForeignFilingClient
    ir_monitor: IrMonitor
    transcript_monitor: TranscriptMonitor
    generator: ReportGenerator
    validator: ReportValidator
    notifier: NotificationService
    http_client: httpx.Client

    def close(self) -> None:
        self.sec_client.close()
        self.foreign_client.close()
        self.ir_monitor.close()
        self.http_client.close()
        self.store.close()


def build_context(settings: Settings, llm_client: Optional[LlmClient] = None) -> PipelineContext:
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

    return PipelineContext(
        settings=settings,
        registry=registry,
        store=store,
        sec_client=sec_client,
        foreign_client=foreign_client,
        ir_monitor=ir_monitor,
        transcript_monitor=transcript_monitor,
        generator=generator,
        validator=validator,
        notifier=notifier,
        http_client=http_client,
    )


# --- Document fetching, caching, and validation -----------------------------


def fetch_document(ctx: PipelineContext, filing: Filing) -> Optional[ParsedDocument]:
    """Fetch (or load from local cache), validate, and parse a filing's
    source document, populating `filing.sha256_hash`/`local_cached_file_path`
    on success. Returns None (after logging) on any network or malformed-
    content failure, so callers can degrade gracefully instead of crashing
    the whole run over one bad document.
    """
    if filing.local_cached_file_path and Path(filing.local_cached_file_path).exists():
        content = Path(filing.local_cached_file_path).read_bytes()
        try:
            return parse_document(content, filing.content_type or "", base_url=filing.url)
        except MalformedDocumentError as exc:
            logger.warning("cached document for %s is malformed: %s", filing.url, exc)
            return None

    try:
        response = ctx.http_client.get(filing.url, timeout=ctx.settings.http_timeout_seconds)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        logger.warning("failed to fetch source document %s: %s", filing.url, exc)
        return None

    content = response.content
    content_type = response.headers.get("content-type", "")

    try:
        parsed = parse_document(content, content_type, base_url=filing.url)
    except MalformedDocumentError as exc:
        logger.warning("malformed document at %s: %s", filing.url, exc)
        return None

    sha256_hash = hashlib.sha256(content).hexdigest()
    cache_path = ctx.settings.source_cache_dir / f"{sha256_hash}.bin"
    if not cache_path.exists():
        cache_path.write_bytes(content)

    filing.sha256_hash = sha256_hash
    filing.local_cached_file_path = str(cache_path)
    filing.content_type = content_type
    return parsed


# --- Filing collection --------------------------------------------------


def collect_filings_for_issuer(ctx: PipelineContext, issuer: Issuer) -> list[Filing]:
    filings: list[Filing] = []

    if issuer.sec_cik:
        try:
            sec_filings = ctx.sec_client.get_recent_filings(issuer)
        except httpx.HTTPError as exc:
            logger.error("SEC lookup failed for %s: %s", issuer.canonical_issuer_id, exc)
            sec_filings = []

        for filing in sec_filings:
            if filing.filing_type in _EIGHT_K_LIKE and not filing.is_earnings_related:
                # Not every 8-K/6-K is an earnings announcement: remember we
                # evaluated it (so we don't re-evaluate every 15 minutes)
                # but never surface it as a document/event.
                if not ctx.store.has_seen_filing(filing.dedupe_key()):
                    ctx.store.record_filing_seen(filing)
                continue
            filings.append(filing)

        # For earnings-related 8-Ks/6-Ks not yet seen, pull in Exhibit 99.x
        # documents (press release / financial tables furnished with it).
        for filing in list(filings):
            if (
                filing.source == "sec"
                and filing.filing_type in _EIGHT_K_LIKE
                and not ctx.store.has_seen_filing(filing.dedupe_key())
            ):
                try:
                    filings.extend(ctx.sec_client.get_filing_exhibits(issuer, filing))
                except httpx.HTTPError as exc:
                    logger.error("exhibit lookup failed for %s %s: %s", issuer.canonical_issuer_id, filing.accession_number, exc)

    if issuer.filings_url:
        try:
            filings.extend(ctx.foreign_client.get_recent_filings(issuer))
        except httpx.HTTPError as exc:
            logger.error("foreign filings lookup failed for %s: %s", issuer.canonical_issuer_id, exc)

    if issuer.ir_url:
        try:
            filings.extend(ctx.ir_monitor.find_earnings_announcements(issuer))
        except httpx.HTTPError as exc:
            logger.error("IR monitor lookup failed for %s: %s", issuer.canonical_issuer_id, exc)

    return filings


def _dedupe_against_state(
    ctx: PipelineContext, issuer: Issuer, filings: list[Filing]
) -> tuple[list[Filing], dict[str, ParsedDocument]]:
    """Filter out filings already recorded by exact identity (dedupe_key),
    then fetch+hash the remainder and filter out any whose *content* matches
    a document already seen at a different URL (the "URL changed but the
    document is unchanged" case). Every survivor has been fetched, parsed,
    and cached exactly once; the parsed content is returned alongside (keyed
    by filing URL) so later stages never have to re-fetch it.
    """
    genuinely_new: list[Filing] = []
    fresh_documents: dict[str, ParsedDocument] = {}

    for filing in filings:
        if ctx.store.has_seen_filing(filing.dedupe_key()):
            continue

        parsed = fetch_document(ctx, filing)
        if parsed is None:
            continue  # network failure or malformed content; skip this run, retry next check

        if filing.sha256_hash and ctx.store.has_seen_content_hash(filing.sha256_hash):
            logger.info("skipping %s: identical content already seen at a different URL", filing.url)
            ctx.store.record_filing_seen(filing)
            continue

        ctx.store.record_filing_seen(filing)
        if filing.sha256_hash:
            ctx.store.record_content_hash(filing.sha256_hash, issuer.canonical_issuer_id, filing.url)

        # Now that we have the exhibit's actual content, confirm whether an
        # SEC Exhibit 99.x candidate is genuinely earnings-related.
        if filing.source == "sec" and not filing.is_earnings_related and is_exhibit_99_filename(filing.title):
            if is_exhibit_99_earnings_content(parsed.text):
                filing.is_earnings_related = True
                filing.classification_reasons.append("exhibit content confirmed quarterly/annual results")
        if filing.filing_type not in _EIGHT_K_LIKE and filing.source != "sec":
            filing.is_earnings_related = True

        fresh_documents[filing.url] = parsed
        genuinely_new.append(filing)

    kept = [f for f in genuinely_new if f.is_earnings_related or f.filing_type not in _EIGHT_K_LIKE]
    kept_urls = {f.url for f in kept}
    return kept, {url: doc for url, doc in fresh_documents.items() if url in kept_urls}


# --- Event processing --------------------------------------------------


def _handle_amendments(
    ctx: PipelineContext,
    issuer: Issuer,
    event: EarningsEvent,
    new_filings: list[Filing],
    fresh_documents: dict[str, ParsedDocument],
) -> None:
    """For each newly-arrived filing that amends one already on the event,
    compare content and -- only if the amendment materially changes a
    figure or disclosure, and the event has already been delivered -- mark
    the event CORRECTED so it goes out again in the *next* digest as a
    correction. Immaterial amendments (typos, formatting) update the event
    silently and are never re-delivered.
    """
    for candidate in new_filings:
        original = find_amended_filing(event, candidate)
        if original is None:
            continue

        original_doc = fresh_documents.get(original.url) or fetch_document(ctx, original)
        candidate_doc = fresh_documents.get(candidate.url) or fetch_document(ctx, candidate)
        if original_doc is None or candidate_doc is None:
            continue

        material = filings_differ_materially(original_doc.text, candidate_doc.text)
        already_delivered = event.delivery_status == DeliveryStatus.DELIVERED

        if material and already_delivered:
            note = f"Amendment {candidate.filing_form or candidate.filing_type.value} ({candidate.url}) materially changed the previously reported figures."
            event.correction_notes.append(note)
            event.status = EarningsEventStatus.CORRECTED
            event.delivery_status = DeliveryStatus.CORRECTED
            logger.info(
                "material amendment for %s %s queued as a correction for the next digest",
                issuer.canonical_issuer_id, event.fiscal_period_label,
            )
        elif material and not already_delivered:
            # The report was generated (or is in progress) but hasn't gone
            # out in a digest yet -- force it to regenerate from scratch
            # rather than deliver stale figures. SOURCES_PARTIAL is not
            # terminal for derive_pregeneration_status, so process_event
            # will recompute the real status (and regenerate) on this pass.
            event.status = EarningsEventStatus.SOURCES_PARTIAL
            logger.info(
                "material amendment for %s %s arrived before delivery; regenerating before the next digest",
                issuer.canonical_issuer_id, event.fiscal_period_label,
            )
        elif not material:
            logger.info(
                "amendment for %s %s did not materially change figures; updating silently",
                issuer.canonical_issuer_id,
                event.fiscal_period_label,
            )


def _gather_source_documents(
    ctx: PipelineContext, event: EarningsEvent, fresh_documents: dict[str, ParsedDocument]
) -> dict[str, ParsedDocument]:
    documents: dict[str, ParsedDocument] = {}
    for filing in event.filings:
        parsed = fresh_documents.get(filing.url) or fetch_document(ctx, filing)
        if parsed is not None:
            documents[filing.url] = parsed
    return documents


def _generate_validate_and_ready(
    ctx: PipelineContext,
    issuer: Issuer,
    event: EarningsEvent,
    kind: str,
    ready_status: EarningsEventStatus,
    generated_status: EarningsEventStatus,
    fresh_documents: dict[str, ParsedDocument],
) -> None:
    """Generate the AI report, fact-check it, and -- if it passes -- mark
    the event `READY_FOR_DIGEST`. This never sends email: the report simply
    waits on the event (delivery_status) for the next digest to pick up."""
    source_documents = _gather_source_documents(ctx, event, fresh_documents)
    ctx.generator.generate(issuer, event, source_documents, kind=kind)
    ctx.store.upsert_event(event)

    report_text = event.full_report_markdown if kind == "full_earnings_report" else event.flash_report_markdown
    result = ctx.validator.validate(report_text, source_documents)

    blocking = [issue for issue in result.issues if issue.severity == "blocking"]
    warnings = [issue for issue in result.issues if issue.severity == "warning"]
    event.validation_issues = result.issues

    if blocking:
        event.status = EarningsEventStatus.VALIDATION_FAILED
        ctx.store.upsert_event(event)
        logger.error(
            "report for %s %s failed validation: %s",
            issuer.canonical_issuer_id,
            event.fiscal_period_label,
            [i.model_dump() for i in blocking],
        )
        return

    if warnings:
        event.status = EarningsEventStatus.VALIDATION_WARNING
        ctx.store.upsert_event(event)
        logger.warning(
            "report for %s %s has non-blocking validation warnings: %s",
            issuer.canonical_issuer_id,
            event.fiscal_period_label,
            [i.model_dump() for i in warnings],
        )

    event.status = ready_status
    ctx.store.upsert_event(event)

    now = datetime.now(timezone.utc)
    if generated_status == EarningsEventStatus.FLASH_SENT:
        event.flash_ready_at = now
    else:
        event.full_report_ready_at = now
    event.status = generated_status
    event.delivery_status = DeliveryStatus.READY_FOR_DIGEST
    ctx.store.upsert_event(event)
    logger.info(
        "%s generated for %s %s; ready for the next digest",
        generated_status.value, issuer.canonical_issuer_id, event.fiscal_period_label,
    )


def _attach_delayed_transcript_if_available(ctx: PipelineContext, issuer: Issuer, event: EarningsEvent) -> None:
    """Check for and silently attach an issuer's earnings-call transcript
    to an event that doesn't have one yet -- with NO re-send, whether the
    event is still awaiting its full report or already sent one. This is
    what makes "a transcript is later added to an existing event" (dedup
    rule) actually work: transcripts aren't discovered via the same
    new-filing feed as SEC/IR press releases, so without an explicit,
    repeatable check here a transcript arriving after FULL_REPORT_SENT
    would never be picked up on a later `check` cycle.
    """
    if not issuer.ir_url or event.has_filing_type(FilingType.TRANSCRIPT):
        return
    transcript = ctx.transcript_monitor.find_transcript(issuer, event)
    if transcript is not None and not ctx.store.has_seen_filing(transcript.dedupe_key()):
        ctx.store.record_filing_seen(transcript)
        event.filings.append(transcript)
        event.last_updated_at = datetime.now(timezone.utc)
        ctx.store.upsert_event(event)
        logger.info(
            "attached delayed transcript for %s %s (no re-send)", issuer.canonical_issuer_id, event.fiscal_period_label
        )


def process_event(
    ctx: PipelineContext,
    issuer: Issuer,
    event: EarningsEvent,
    new_filings: list[Filing],
    fresh_documents: Optional[dict[str, ParsedDocument]] = None,
) -> None:
    fresh_documents = fresh_documents or {}
    _handle_amendments(ctx, issuer, event, new_filings, fresh_documents)
    if event.status == EarningsEventStatus.CORRECTED:
        return

    if event.status == EarningsEventStatus.FULL_REPORT_SENT:
        _attach_delayed_transcript_if_available(ctx, issuer, event)
        return

    if event.status == EarningsEventStatus.FLASH_SENT and not event.has_periodic_filing():
        # Nothing new that requires re-generating/re-sending yet.
        return

    is_new = event.first_detected_at == event.last_updated_at
    event.status = derive_pregeneration_status(event, issuer, is_new)
    ctx.store.upsert_event(event)

    if event.status == EarningsEventStatus.TRANSCRIPT_PENDING:
        _attach_delayed_transcript_if_available(ctx, issuer, event)
        event.status = EarningsEventStatus.FILING_COMPLETE

    if event.status == EarningsEventStatus.FLASH_READY:
        _generate_validate_and_ready(
            ctx, issuer, event, choose_report_kind(event),
            EarningsEventStatus.FLASH_READY, EarningsEventStatus.FLASH_SENT,
            fresh_documents,
        )
    elif event.status == EarningsEventStatus.FILING_COMPLETE:
        _generate_validate_and_ready(
            ctx, issuer, event, "full_earnings_report",
            EarningsEventStatus.FULL_REPORT_READY, EarningsEventStatus.FULL_REPORT_SENT,
            fresh_documents,
        )
    else:
        ctx.store.upsert_event(event)


def _check_for_delayed_transcripts(ctx: PipelineContext, issuer: Issuer, skip_event_keys: frozenset[str]) -> None:
    """Transcripts are discovered by actively polling the IR page, not by
    showing up in the SEC/foreign/press-release feeds checked above -- so
    this runs every cycle regardless of whether any new filing arrived,
    for any of this issuer's events still missing one. `skip_event_keys`
    excludes events already handled earlier in this same cycle, so an
    issuer whose report was just completed doesn't get its IR page hit
    twice in one run.
    """
    if not issuer.ir_url:
        return
    for event in ctx.store.list_events_by_status(
        [EarningsEventStatus.FULL_REPORT_SENT, EarningsEventStatus.FLASH_SENT]
    ):
        if event.issuer_id == issuer.canonical_issuer_id and event.event_key() not in skip_event_keys:
            _attach_delayed_transcript_if_available(ctx, issuer, event)


def process_issuer(ctx: PipelineContext, issuer: Issuer) -> None:
    logger.info("checking issuer %s (%s)", issuer.canonical_issuer_id, issuer.legal_name)
    raw_filings = collect_filings_for_issuer(ctx, issuer)
    new_filings, fresh_documents = _dedupe_against_state(ctx, issuer, raw_filings)

    handled_event_keys: set[str] = set()
    if new_filings:
        grouped_events = group_filings_into_events(issuer, new_filings)
        # Capture each group's filings before merge_into_state potentially
        # extends a pre-existing event's filing list in place -- matching
        # on event_key (rather than re-filtering new_filings by
        # period_end_date) stays correct even for events whose period
        # couldn't be determined (period_end_date falls back to the
        # filed-on date, which no individual filing's fiscal_period_end
        # will equal).
        new_filings_by_event_key = {event.event_key(): list(event.filings) for event in grouped_events}
        changed_events = merge_into_state(ctx.store, issuer, grouped_events)

        for event in changed_events:
            handled_event_keys.add(event.event_key())
            this_events_new_filings = new_filings_by_event_key.get(event.event_key(), [])
            try:
                process_event(ctx, issuer, event, this_events_new_filings, fresh_documents)
            except Exception:
                logger.exception(
                    "unhandled error processing event %s %s", issuer.canonical_issuer_id, event.fiscal_period_label
                )

    _check_for_delayed_transcripts(ctx, issuer, frozenset(handled_event_keys))


def maybe_send_digest(ctx: PipelineContext, now: Optional[datetime] = None, force: bool = False) -> bool:
    """Send the twice-daily digest (6am/6pm America/New_York) if a slot is
    due. Builds the digest fresh from every event with delivery_status
    READY_FOR_DIGEST or CORRECTED (never from pre-rendered content -- there
    is none), sends it, and only *then* marks those events DELIVERED. If
    the send fails (or --dry-run/no recipients suppress it), nothing is
    marked delivered and the digest checkpoint is not advanced, so the same
    events are retried on the next `check` invocation rather than lost --
    this is what makes delivery exactly-once and safe across an SMTP
    failure or an application restart. Evaluated independently of
    `scheduler.is_due` (the per-issuer polling gate) so a digest slot is
    never skipped just because a regular check wasn't otherwise due.
    """
    now = now or datetime.now(timezone.utc)
    last_digest_raw = ctx.store.get_last_checked(GLOBAL_SCHEDULER_ISSUER_ID, DIGEST_SOURCE)
    last_digest = datetime.fromisoformat(last_digest_raw) if last_digest_raw else None
    if not force and not scheduler.is_digest_due(now, last_digest):
        return False

    pending = ctx.store.list_events_by_delivery_status([DeliveryStatus.READY_FOR_DIGEST, DeliveryStatus.CORRECTED])
    events_with_issuer = [(ctx.registry.get_issuer(event.issuer_id), event) for event in pending]

    content = (
        digest_builder.build_digest(ctx.registry.monitored_issuers(), events_with_issuer, now)
        if events_with_issuer
        else digest_builder.build_no_updates_digest(now)
    )
    digest_id = now.isoformat()

    if ctx.settings.dry_run:
        logger.info("DRY_RUN enabled; not sending digest %s (%d event(s))", digest_id, len(events_with_issuer))
        return False

    if not ctx.settings.email_recipients:
        logger.warning(
            "no EMAIL_TO recipients configured; digest %s not sent, %d event(s) remain pending",
            digest_id, len(events_with_issuer),
        )
        return False

    try:
        ctx.notifier.send_digest_email(content.subject, content.text_body, content.html_body, ctx.settings.email_recipients)
    except Exception:
        logger.exception("digest %s failed to send; will retry on the next check", digest_id)
        ctx.store.record_digest(digest_id, now.isoformat(), len(events_with_issuer), "FAILED")
        return False

    for _, event in events_with_issuer:
        event.delivery_status = DeliveryStatus.DELIVERED
        event.digest_sent_at = now
        event.digest_id = digest_id
        ctx.store.upsert_event(event)

    ctx.store.record_digest(digest_id, now.isoformat(), len(events_with_issuer), "SENT" if events_with_issuer else "NO_UPDATES")
    ctx.store.set_last_checked(GLOBAL_SCHEDULER_ISSUER_ID, DIGEST_SOURCE, now.isoformat())
    logger.info("digest %s sent (%d event(s))", digest_id, len(events_with_issuer))
    return True


def close_stale_events(ctx: PipelineContext) -> None:
    now = datetime.now(timezone.utc)
    for event in ctx.store.list_events_by_status([EarningsEventStatus.FULL_REPORT_SENT]):
        if not event.last_updated_at:
            continue
        last_updated = event.last_updated_at
        if last_updated.tzinfo is None:
            last_updated = last_updated.replace(tzinfo=timezone.utc)
        if now - last_updated >= CLOSE_AFTER:
            event.status = EarningsEventStatus.CLOSED
            event.closed_at = now
            ctx.store.upsert_event(event)
            logger.info("closed stale event %s", event.event_key())


# --- CLI commands ------------------------------------------------------


def cmd_validate_tickers(settings: Settings) -> int:
    registry = IssuerRegistry.load(settings.config_dir)
    issuers = registry.all_issuers()
    monitored = [i for i in issuers if i.monitoring_enabled]

    rows = []
    for issuer in monitored:
        rows.append(
            [
                issuer.primary_ticker,
                issuer.primary_ticker,
                issuer.legal_name,
                issuer.exchange,
                issuer.country_of_incorporation,
                issuer.sec_cik or issuer.other_regulator_id or "",
                "SEC EDGAR" if issuer.sec_cik else (issuer.filings_url or ""),
                issuer.canonical_issuer_id,
                "VERIFIED_ACTIVE" if issuer.issuer_type.value == "domestic" else "VERIFIED_FOREIGN",
                str(issuer.monitoring_enabled),
                issuer.notes or "",
            ]
        )

    output_dir = settings.output_reports_dir.parent
    output_dir.mkdir(parents=True, exist_ok=True)
    with open(output_dir / "ticker_validation_report.csv", "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "Raw ticker", "Normalized ticker", "Legal company name", "Exchange", "Country",
                "CIK or regulator ID", "Primary filing source", "Canonical issuer ID", "Status",
                "Monitoring enabled", "Notes",
            ]
        )
        writer.writerows(rows)

    print(f"Validated {len(monitored)} monitored issuers, {len(issuers) - len(monitored)} excluded.")
    print(f"Wrote {output_dir / 'ticker_validation_report.csv'}")
    return 0


def cmd_check(settings: Settings, ticker: Optional[str], issuer_id: Optional[str], force: bool) -> int:
    ctx = build_context(settings)
    targeted = ticker is not None or issuer_id is not None

    try:
        if not targeted:
            now = datetime.now(timezone.utc)
            # Evaluated on every invocation, independent of the polling-cadence
            # gate below (and of --force, which only concerns that gate), so
            # a 6am/6pm digest slot is never skipped just because a full
            # check wasn't otherwise due yet.
            maybe_send_digest(ctx, now)

            last_checked_raw = ctx.store.get_last_checked(GLOBAL_SCHEDULER_ISSUER_ID, GLOBAL_SCHEDULER_SOURCE)
            last_checked = datetime.fromisoformat(last_checked_raw) if last_checked_raw else None
            if not force and not scheduler.is_due(now, last_checked):
                logger.info("not due for a full check yet (last checked %s); skipping", last_checked)
                return 0
            # Record this run's timestamp even when --force bypassed the
            # gate, so the schedule reflects when work actually happened.
            ctx.store.set_last_checked(GLOBAL_SCHEDULER_ISSUER_ID, GLOBAL_SCHEDULER_SOURCE, now.isoformat())

        if ticker is not None:
            issuer = ctx.registry.resolve_ticker(ticker)
            if issuer is None:
                print(f"'{ticker}' is not a monitored ticker (see config/unresolved_tickers.yaml).")
                return 1
            issuers = [issuer]
        elif issuer_id is not None:
            issuer = ctx.registry.get_issuer(issuer_id)
            issuers = [issuer]
        else:
            issuers = ctx.registry.monitored_issuers()

        for issuer in issuers:
            process_issuer(ctx, issuer)

        if not targeted:
            close_stale_events(ctx)
    finally:
        ctx.close()
    return 0


def cmd_replay(settings: Settings, ticker: str, accession: str) -> int:
    ctx = build_context(settings)
    try:
        issuer = ctx.registry.resolve_ticker(ticker)
        if issuer is None:
            print(f"'{ticker}' is not a monitored ticker.")
            return 1

        filing = ctx.store.get_filing_by_accession(accession)
        if filing is None:
            print(f"No previously-recorded filing with accession number {accession}.")
            return 1

        parsed = fetch_document(ctx, filing)
        if parsed is None:
            print("Could not fetch/parse the source document for replay.")
            return 1
        fresh_documents = {filing.url: parsed}

        events = group_filings_into_events(issuer, [filing])
        changed = merge_into_state(ctx.store, issuer, events)
        for event in changed:
            process_event(ctx, issuer, event, [filing], fresh_documents)
        print(f"Replayed accession {accession} for {issuer.canonical_issuer_id}.")
    finally:
        ctx.close()
    return 0


def cmd_regenerate(settings: Settings, event_id: str) -> int:
    ctx = build_context(settings)
    try:
        event = ctx.store.get_event_by_key(event_id)
        if event is None:
            print(f"No event found with id '{event_id}'.")
            return 1
        issuer = ctx.registry.get_issuer(event.issuer_id)

        # Clear any prior blocking result so process_event re-derives status
        # from scratch rather than treating it as already terminal.
        if event.status == EarningsEventStatus.VALIDATION_FAILED:
            event.status = (
                EarningsEventStatus.FILING_COMPLETE if event.has_periodic_filing() else EarningsEventStatus.FLASH_READY
            )

        process_event(ctx, issuer, event, event.filings)
        print(f"Regenerated event {event_id} (status now {event.status.value}).")
    finally:
        ctx.close()
    return 0


def cmd_list_pending(settings: Settings) -> int:
    ctx = build_context(settings)
    try:
        pending_statuses = [s for s in EarningsEventStatus if s != EarningsEventStatus.CLOSED]
        events = ctx.store.list_events_by_status(pending_statuses)
        if not events:
            print("No pending events.")
            return 0
        for event in events:
            print(f"{event.event_key()}  {event.status.value:20s}  {event.fiscal_period_label}  filings={len(event.filings)}")
    finally:
        ctx.close()
    return 0


def cmd_health_check(settings: Settings) -> int:
    ok = True

    try:
        registry = IssuerRegistry.load(settings.config_dir)
        print(f"config: OK ({len(registry.monitored_issuers())} monitored issuers)")
    except Exception as exc:
        print(f"config: FAILED ({exc})")
        ok = False

    for name in ("filing_alert.md", "earnings_flash.md", "full_earnings_report.md", "fact_checker.md"):
        path = settings.prompts_dir / name
        print(f"prompt {name}: {'OK' if path.exists() else 'MISSING'}")
        ok = ok and path.exists()

    try:
        store = SqliteStateStore(settings.database_path)
        store.close()
        print("database: OK")
    except Exception as exc:
        print(f"database: FAILED ({exc})")
        ok = False

    if not settings.sec_user_agent or "unset@example.com" in settings.sec_user_agent:
        print("SEC_USER_AGENT: WARNING (still using the default placeholder contact email)")
    else:
        print("SEC_USER_AGENT: OK")

    if not settings.email_recipients:
        print("EMAIL_TO: WARNING (no recipients configured)")
    else:
        print(f"EMAIL_TO: OK ({len(settings.email_recipients)} recipient(s))")

    print("OVERALL:", "OK" if ok else "FAILED")
    return 0 if ok else 1


def cmd_send_digest(settings: Settings, force: bool) -> int:
    ctx = build_context(settings)
    try:
        sent = maybe_send_digest(ctx, force=force)
        if sent:
            print(f"Digest sent to {settings.email_recipients}.")
        elif settings.dry_run:
            print("Dry run: digest evaluated but not sent (see logs for what would have gone out).")
        elif not settings.email_recipients:
            print("No EMAIL_TO recipients configured; digest not sent.")
        else:
            print(
                "Not due for a digest yet (next slot is 6:00am or 6:00pm America/New_York), "
                "or the send failed -- see logs; use --force to bypass the schedule gate."
            )
    finally:
        ctx.close()
    return 0


def cmd_send_test_email(settings: Settings) -> int:
    notifier = NotificationService(
        smtp_host=settings.smtp_host,
        smtp_port=settings.smtp_port,
        smtp_username=settings.smtp_username,
        smtp_password=settings.smtp_password,
        smtp_use_tls=settings.smtp_use_tls,
        email_from=settings.email_from,
        dry_run=settings.dry_run,
    )
    notifier.send_test_email(settings.email_recipients)
    print(f"Test email {'(dry run, not actually sent) ' if settings.dry_run else ''}dispatched to {settings.email_recipients}.")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="earnings-monitor")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("validate-tickers", help="Re-derive the ticker validation report from config/.")

    check_parser = subparsers.add_parser("check", help="Check monitored issuers for new filings and send any ready reports.")
    check_parser.add_argument("--ticker", help="Only check this ticker (bypasses the polling-cadence gate).")
    check_parser.add_argument("--issuer-id", help="Only check this canonical issuer ID (bypasses the polling-cadence gate).")
    check_parser.add_argument("--dry-run", action="store_true", help="Generate/validate reports but do not send email.")
    check_parser.add_argument("--force", action="store_true", help="Run even if the polling cadence says it's not due yet.")

    replay_parser = subparsers.add_parser("replay", help="Reprocess a specific already-seen filing by accession number.")
    replay_parser.add_argument("--ticker", required=True)
    replay_parser.add_argument("--accession", required=True)

    regenerate_parser = subparsers.add_parser("regenerate", help="Regenerate and re-attempt an existing event.")
    regenerate_parser.add_argument("--event-id", required=True)

    subparsers.add_parser("list-pending", help="List all non-closed earnings events.")
    subparsers.add_parser("health-check", help="Check configuration, prompts, database, and env vars.")

    digest_parser = subparsers.add_parser(
        "send-digest", help="Send the 6am/6pm digest now if due (everything READY_FOR_DIGEST/CORRECTED since the last one)."
    )
    digest_parser.add_argument("--force", action="store_true", help="Send now even if a digest slot isn't due yet.")
    digest_parser.add_argument("--dry-run", action="store_true", help="Evaluate but do not actually send or mark events delivered.")

    subparsers.add_parser("send-test-email", help="Send a test email to confirm SMTP delivery works.")

    args = parser.parse_args(argv)
    settings = get_settings()
    if getattr(args, "dry_run", False):
        settings.dry_run = True

    configure_logging(settings)

    if args.command == "validate-tickers":
        return cmd_validate_tickers(settings)
    if args.command == "check":
        return cmd_check(settings, args.ticker, args.issuer_id, args.force)
    if args.command == "replay":
        return cmd_replay(settings, args.ticker, args.accession)
    if args.command == "regenerate":
        return cmd_regenerate(settings, args.event_id)
    if args.command == "list-pending":
        return cmd_list_pending(settings)
    if args.command == "health-check":
        return cmd_health_check(settings)
    if args.command == "send-digest":
        return cmd_send_digest(settings, args.force)
    if args.command == "send-test-email":
        return cmd_send_test_email(settings)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
