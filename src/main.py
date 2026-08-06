"""CLI entrypoint for the earnings monitor.

Usage:
    python -m src.main check
    python -m src.main send-digest
    python -m src.main send-test-email
    python -m src.main health-check
    python -m src.main run              # persistent scheduler (see src/scheduler.py)
"""
from __future__ import annotations

import argparse
import logging
import logging.handlers
import sys
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

import httpx

from src import classify
from src.config import Company, CompanyRegistry, Settings, get_settings
from src.db import Database
from src.fetching import MalformedDocumentError, ThrottledClient, fetch_and_parse, parse_document
from src.foreign_client import ForeignClient
from src.sec_client import RawFiling, SecClient
from src.summarizer import AnthropicLlmClient, LlmClient, summarize_event

logger = logging.getLogger("earnings_monitor")

_CURRENT_REPORT_FORMS = frozenset({"8-K", "8-K/A", "6-K", "6-K/A"})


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
    registry: CompanyRegistry
    db: Database
    sec_client: SecClient
    foreign_client: ForeignClient
    llm_client: Optional[LlmClient]

    def close(self) -> None:
        self.sec_client.close()
        self.foreign_client.close()
        self.db.close()


def _build_llm_client(settings: Settings) -> Optional[LlmClient]:
    """AI summaries are best-effort: an unconfigured/broken LLM must never
    stop filing detection and storage, which is the reliability-critical
    half of `check`. Falls back to None (summarizer renders "unavailable"
    placeholders) rather than raising."""
    if not settings.anthropic_api_key:
        logger.warning("ANTHROPIC_API_KEY not set; AI summaries will be unavailable")
        return None
    try:
        return AnthropicLlmClient(api_key=settings.anthropic_api_key, model=settings.anthropic_model)
    except Exception as exc:
        logger.warning("could not initialize Anthropic client; AI summaries will be unavailable: %s", exc)
        return None


def build_context(settings: Settings) -> PipelineContext:
    settings.ensure_directories()
    registry = CompanyRegistry.load(settings.config_dir)
    db = Database(settings.database_path)
    for company in registry.all():
        db.upsert_company(company)

    sec_client = SecClient(
        user_agent=settings.sec_user_agent,
        requests_per_second=settings.sec_requests_per_second,
        timeout_seconds=settings.http_timeout_seconds,
        max_retries=settings.http_max_retries,
    )
    foreign_client = ForeignClient(
        user_agent=settings.sec_user_agent,
        requests_per_second=settings.foreign_requests_per_second,
        timeout_seconds=settings.http_timeout_seconds,
        max_retries=settings.http_max_retries,
    )
    llm_client = _build_llm_client(settings)
    return PipelineContext(
        settings=settings,
        registry=registry,
        db=db,
        sec_client=sec_client,
        foreign_client=foreign_client,
        llm_client=llm_client,
    )


# --- Filing collection -------------------------------------------------


def _collect_sec_candidates(ctx: PipelineContext, company: Company) -> list[RawFiling]:
    """Recent SEC filings, plus (for unresolved 8-K/6-Ks) their Exhibit 99.x
    candidates so exhibit content can confirm earnings-relatedness even
    when the item/title signal alone doesn't."""
    try:
        filings = ctx.sec_client.get_recent_filings(company)
    except httpx.HTTPError as exc:
        logger.error("SEC lookup failed for %s: %s", company.ticker, exc)
        return []

    candidates = list(filings)
    for filing in filings:
        if filing.form_type not in _CURRENT_REPORT_FORMS:
            continue
        if ctx.db.has_seen_document(filing.dedupe_key()):
            continue
        try:
            candidates.extend(ctx.sec_client.get_filing_exhibits(company, filing))
        except httpx.HTTPError as exc:
            logger.error("exhibit lookup failed for %s %s: %s", company.ticker, filing.accession_number, exc)
    return candidates


def _resolve_current_report_classification(candidates: list[RawFiling]) -> None:
    """Promote an 8-K/6-K to is_earnings_related=True if any of its fetched
    Exhibit 99.x candidates turned out to contain earnings content. Mutates
    in place; candidates must already have is_earnings_related set from
    exhibit content classification (done during document fetch)."""
    by_accession: dict[str, list[RawFiling]] = {}
    for c in candidates:
        if c.exhibit_of:
            by_accession.setdefault(c.exhibit_of, []).append(c)

    for filing in candidates:
        if filing.form_type in _CURRENT_REPORT_FORMS and not filing.is_earnings_related and not filing.exhibit_of:
            exhibits = by_accession.get(filing.accession_number or "", [])
            if any(e.is_earnings_related for e in exhibits):
                filing.is_earnings_related = True
                filing.classification_reasons.append("exhibit content confirmed quarterly/annual results")


# --- Document fetch + dedup ---------------------------------------------


@dataclass
class FetchedCandidate:
    filing: RawFiling
    text: str
    sha256_hash: str


def _fetch_candidate(ctx: PipelineContext, client: ThrottledClient, filing: RawFiling) -> Optional[FetchedCandidate]:
    parsed = fetch_and_parse(client, filing.url, ctx.settings.source_cache_dir)
    if parsed is None:
        return None
    if filing.exhibit_of and classify.is_exhibit_99_earnings_content(parsed.text):
        filing.is_earnings_related = True
        filing.classification_reasons.append("exhibit content contains quarterly/annual results language")
    return FetchedCandidate(filing=filing, text=parsed.text, sha256_hash=parsed.sha256_hash)


# --- Event processing ----------------------------------------------------


def _amendment_is_material(ctx: PipelineContext, event_id: int, candidate: FetchedCandidate) -> bool:
    base_form = candidate.filing.form_type[:-2] if candidate.filing.is_amendment else candidate.filing.form_type
    for existing in ctx.db.filings_for_event(event_id):
        if existing.form_type != base_form or not existing.sha256_hash:
            continue
        cache_path = ctx.settings.source_cache_dir / f"{existing.sha256_hash}.bin"
        if not cache_path.exists():
            return True  # can't compare; be conservative and treat as material
        try:
            original_doc = parse_document(cache_path.read_bytes(), "", base_url=existing.url)
        except MalformedDocumentError:
            return True
        return classify.differs_materially(original_doc.text, candidate.text)
    return True  # no prior filing of the same base form to compare against


def _gather_event_documents(
    ctx: PipelineContext, event_id: int, latest: FetchedCandidate
) -> list[tuple[str, str]]:
    """(title, text) pairs for every filing recorded against an event so
    far, for feeding to the summarizer. The just-fetched candidate's text
    is reused in place (no re-fetch); everything else is re-read from the
    local content-hash cache written during the original fetch."""
    documents: list[tuple[str, str]] = []
    for record in ctx.db.filings_for_event(event_id):
        if record.dedupe_key == latest.filing.dedupe_key():
            documents.append((record.title or record.form_type, latest.text))
            continue
        if not record.sha256_hash:
            continue
        cache_path = ctx.settings.source_cache_dir / f"{record.sha256_hash}.bin"
        if not cache_path.exists():
            continue
        try:
            parsed = parse_document(cache_path.read_bytes(), "", base_url=record.url)
        except MalformedDocumentError:
            continue
        documents.append((record.title or record.form_type, parsed.text))
    return documents


def _regenerate_summary(
    ctx: PipelineContext, company: Company, event_id: int, fiscal_period_label: str, candidate: FetchedCandidate, now: datetime
) -> None:
    """Best-effort: an AI summary failure never blocks filing storage,
    which already completed before this runs. Only called for events that
    are still undelivered, so the summary always reflects the full set of
    source documents that will actually go out in the next digest."""
    documents = _gather_event_documents(ctx, event_id, candidate)
    summary = summarize_event(
        ctx.llm_client,
        company_name=company.legal_name,
        ticker=company.ticker,
        fiscal_period_label=fiscal_period_label,
        documents=documents,
    )
    ctx.db.set_summary(event_id, summary.to_json(), now.isoformat())
    if summary.error:
        logger.warning("AI summary for %s %s: %s", company.ticker, fiscal_period_label, summary.error)


def _store_candidate(ctx: PipelineContext, company: Company, candidate: FetchedCandidate, now: datetime) -> bool:
    """Create/update the earnings event for a confirmed-earnings-related,
    freshly-fetched candidate document. Returns True if a new event or a
    material amendment reopened an event (i.e. digest-worthy activity)."""
    filing = candidate.filing
    now_iso = now.isoformat()

    label = classify.compute_period_label(
        period_end=filing.period_end_date,
        form_type=filing.form_type,
        fiscal_year_end_month=company.fiscal_year_end_month,
        title=filing.title,
        filed_date=filing.filing_date,
    )

    existing = ctx.db.get_event(company.ticker, label)
    digest_worthy = False

    if existing is None:
        event_id = ctx.db.create_event(
            company.ticker, label, filing.period_end_date.isoformat() if filing.period_end_date else None, now_iso
        )
        digest_worthy = True
        logger.info("new earnings event: %s %s", company.ticker, label)
    else:
        event_id = existing.id
        if existing.delivered and filing.is_amendment:
            if _amendment_is_material(ctx, event_id, candidate):
                ctx.db.mark_amendment_pending(event_id, now_iso)
                digest_worthy = True
                logger.info("material amendment reopened event: %s %s", company.ticker, label)
            else:
                logger.info("immaterial amendment for %s %s; updating silently", company.ticker, label)
        ctx.db.touch_event(event_id, now_iso, add_form_type=filing.form_type)

    ctx.db.insert_filing(
        event_id=event_id,
        ticker=company.ticker,
        source=filing.source,
        form_type=filing.form_type,
        title=filing.title,
        url=filing.url,
        accession_number=filing.accession_number,
        filing_date=filing.filing_date.isoformat() if filing.filing_date else None,
        period_end_date=filing.period_end_date.isoformat() if filing.period_end_date else None,
        sha256_hash=candidate.sha256_hash,
        dedupe_key=filing.dedupe_key(),
        fetched_at=now_iso,
    )

    fresh_event = ctx.db.get_event_by_id(event_id)
    if fresh_event is not None and not fresh_event.delivered:
        _regenerate_summary(ctx, company, event_id, label, candidate, now)

    return digest_worthy


def process_company(ctx: PipelineContext, company: Company) -> int:
    """Check one company for new earnings-related filings. Returns the
    number of digest-worthy events created/reopened."""
    logger.info("checking %s (%s)", company.ticker, company.legal_name)

    if company.sec_cik:
        candidates = _collect_sec_candidates(ctx, company)
        http_client = ctx.sec_client.http
    else:
        try:
            candidates = ctx.foreign_client.get_recent_filings(company)
        except httpx.HTTPError as exc:
            logger.error("foreign filings lookup failed for %s: %s", company.ticker, exc)
            candidates = []
        http_client = ctx.foreign_client.http

    now = datetime.now(timezone.utc)
    digest_worthy_count = 0

    # First pass: fetch every not-yet-seen candidate's content so exhibit
    # classification can promote its parent 8-K/6-K before we decide what
    # to keep.
    fetched: dict[str, FetchedCandidate] = {}
    for candidate in candidates:
        key = candidate.dedupe_key()
        if ctx.db.has_seen_document(key):
            continue
        result = _fetch_candidate(ctx, http_client, candidate)
        if result is None:
            continue  # network/parse failure; retry next check cycle
        fetched[key] = result

    _resolve_current_report_classification([f.filing for f in fetched.values()])

    for key, candidate in fetched.items():
        filing = candidate.filing
        is_earnings = filing.is_earnings_related or filing.form_type not in _CURRENT_REPORT_FORMS

        if not is_earnings:
            ctx.db.record_seen_document(key, company.ticker, candidate.sha256_hash, now.isoformat())
            continue

        if ctx.db.has_content_hash(company.ticker, candidate.sha256_hash):
            logger.info("skipping %s: identical content already recorded under a different URL", filing.url)
            ctx.db.record_seen_document(key, company.ticker, candidate.sha256_hash, now.isoformat())
            continue

        if _store_candidate(ctx, company, candidate, now):
            digest_worthy_count += 1
        ctx.db.record_seen_document(key, company.ticker, candidate.sha256_hash, now.isoformat())

    return digest_worthy_count


def run_check(ctx: PipelineContext, tickers: Optional[list[str]] = None) -> int:
    if tickers:
        companies = []
        for ticker in tickers:
            company = ctx.registry.resolve(ticker)
            if company is None:
                print(f"'{ticker}' is not a monitored ticker (see config/unresolved_tickers.yaml).")
                continue
            companies.append(company)
    else:
        companies = ctx.registry.monitored()

    total_new = 0
    for company in companies:
        try:
            total_new += process_company(ctx, company)
        except Exception:
            logger.exception("unhandled error checking %s", company.ticker)
    logger.info("check complete: %d companies, %d new/reopened events", len(companies), total_new)
    return total_new


# --- CLI commands ---------------------------------------------------------


def cmd_check(settings: Settings, tickers: Optional[list[str]]) -> int:
    ctx = build_context(settings)
    try:
        run_check(ctx, tickers)
    finally:
        ctx.close()
    return 0


def cmd_send_digest(settings: Settings) -> int:
    raise NotImplementedError("send-digest lands in milestone 3 (src/notify.py)")


def cmd_send_test_email(settings: Settings) -> int:
    raise NotImplementedError("send-test-email lands in milestone 3 (src/notify.py)")


def cmd_health_check(settings: Settings) -> int:
    raise NotImplementedError("health-check lands in milestone 4 (src/scheduler.py)")


def cmd_run(settings: Settings) -> int:
    raise NotImplementedError("run (the persistent scheduler) lands in milestone 4 (src/scheduler.py)")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="earnings-monitor")
    subparsers = parser.add_subparsers(dest="command", required=True)

    check_parser = subparsers.add_parser("check", help="Check all monitored companies for new earnings filings.")
    check_parser.add_argument("--ticker", action="append", dest="tickers", help="Only check this ticker (may repeat).")

    subparsers.add_parser("send-digest", help="Generate and send the next digest.")
    subparsers.add_parser("send-test-email", help="Send a test email to confirm SMTP delivery works.")
    subparsers.add_parser("health-check", help="Verify config, database, and external connectivity.")
    subparsers.add_parser("run", help="Run the persistent scheduler (15-min checks, 7am/7pm ET digests).")

    args = parser.parse_args(argv)
    settings = get_settings()
    configure_logging(settings)

    if args.command == "check":
        return cmd_check(settings, args.tickers)
    if args.command == "send-digest":
        return cmd_send_digest(settings)
    if args.command == "send-test-email":
        return cmd_send_test_email(settings)
    if args.command == "health-check":
        return cmd_health_check(settings)
    if args.command == "run":
        return cmd_run(settings)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
