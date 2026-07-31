"""Matches newly-discovered filings to a fiscal-period earnings event.

Because an issuer can surface the same earnings event through multiple
sources (SEC 8-K, IR press release, foreign regulator filing) and multiple
ticker aliases, this module is what guarantees "one report per earnings
event" regardless of how many raw filings fed into it: everything is keyed
by (canonical issuer_id, period_end_date), never by ticker, source, or
filed-on-the-same-day coincidence.

Fiscal quarter/year are computed deterministically from an issuer's
`fiscal_year_end_month` rather than assumed to be a calendar quarter, so
issuers with a non-calendar fiscal year (e.g. a June 30 year end) are
labeled correctly.
"""
from __future__ import annotations

import calendar
from datetime import date, datetime, timezone
from typing import Optional

from src.filing_classifier import extract_calendar_year, extract_quarter_number, extract_significant_numbers
from src.models import EarningsEvent, EarningsEventStatus, Filing, Issuer
from src.state_manager import StateStore


# --- Fiscal date math --------------------------------------------------------


def fiscal_year_for_period_end(period_end: date, fiscal_year_end_month: int) -> int:
    """The fiscal year (labeled by the calendar year in which it ends) that
    a given period-end date falls within."""
    if period_end.month <= fiscal_year_end_month:
        return period_end.year
    return period_end.year + 1


def fiscal_quarter_for_period_end(period_end: date, fiscal_year_end_month: int) -> int:
    """1-4: how many quarters into the fiscal year this period end falls,
    e.g. for a June 30 fiscal-year-end issuer, a September 30 period end is
    Q1 and a March 31 period end is Q3."""
    fiscal_year_start_month = fiscal_year_end_month % 12 + 1
    months_into_fiscal_year = (period_end.month - fiscal_year_start_month) % 12
    return months_into_fiscal_year // 3 + 1


def _last_day_of_month(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def fiscal_year_end_date(fiscal_year: int, fiscal_year_end_month: int) -> date:
    return _last_day_of_month(fiscal_year, fiscal_year_end_month)


def quarter_end_date(fiscal_year: int, fiscal_year_end_month: int, quarter: int) -> date:
    """The calendar date on which a given fiscal quarter ends, for an issuer
    with the given fiscal year end month. Assumes month-end quarter/year
    boundaries, which holds for every issuer in this universe."""
    fye = fiscal_year_end_date(fiscal_year, fiscal_year_end_month)
    months_back = (4 - quarter) * 3
    total_month_index = (fye.year * 12 + (fye.month - 1)) - months_back
    year, month = divmod(total_month_index, 12)
    return _last_day_of_month(year, month + 1)


def compute_fiscal_label(fiscal_year: int, quarter: Optional[int]) -> str:
    if quarter is None:
        return f"FY{fiscal_year}"
    return f"Q{quarter} FY{fiscal_year}"


def _is_annual_form(filing: Filing) -> bool:
    from src.models import PERIODIC_FILING_TYPES, FilingType

    return filing.filing_type in PERIODIC_FILING_TYPES and filing.filing_type != FilingType.FORM_10Q


def derive_period_fields(filing: Filing, issuer: Issuer) -> None:
    """Populate filing.fiscal_period_end / fiscal_quarter / fiscal_year /
    fiscal_period_label in place, using (in priority order):

    1. An authoritative period-end date already on the filing (e.g. from
       SEC EDGAR's `reportDate` metadata for `sec_client`-sourced filings).
    2. A quarter/year extracted from the document title, converted to an
       estimated period-end date via the issuer's fiscal calendar.

    If neither is available, the filing is left without period fields and
    `group_filings_into_events` will not merge it with anything.
    """
    fye_month = issuer.fiscal_year_end_month

    if filing.fiscal_period_end is not None:
        filing.fiscal_year = fiscal_year_for_period_end(filing.fiscal_period_end, fye_month)
        filing.fiscal_quarter = None if _is_annual_form(filing) else fiscal_quarter_for_period_end(
            filing.fiscal_period_end, fye_month
        )
        filing.fiscal_period_label = compute_fiscal_label(filing.fiscal_year, filing.fiscal_quarter)
        return

    quarter = extract_quarter_number(filing.title)
    year = extract_calendar_year(filing.title)
    if year is None:
        # No genuine period signal anywhere in the title. Deliberately do
        # NOT fall back to the filed-on date's year here: that would merge
        # unrelated same-year filings into one event on exactly the kind
        # of same-time-window assumption this module exists to avoid, just
        # shifted from "same day" to "same year." Leaving the period
        # fields unset means group_filings_into_events will give this
        # filing its own event rather than guessing.
        return

    if quarter is None:
        filing.fiscal_period_end = fiscal_year_end_date(year, fye_month)
        filing.fiscal_year = year
        filing.fiscal_quarter = None
    else:
        filing.fiscal_period_end = quarter_end_date(year, fye_month, quarter)
        filing.fiscal_year = fiscal_year_for_period_end(filing.fiscal_period_end, fye_month)
        filing.fiscal_quarter = quarter
    filing.fiscal_period_label = compute_fiscal_label(filing.fiscal_year, filing.fiscal_quarter)


# --- Grouping into events ----------------------------------------------------


def group_filings_into_events(issuer: Issuer, filings: list[Filing]) -> list[EarningsEvent]:
    """Group a batch of newly-discovered filings for one issuer into
    per-fiscal-period events.

    Filings whose period cannot be determined each become their own
    single-filing event (keyed by their own dedupe key) rather than being
    bucketed together by filed-date, since same-day filings are never
    assumed to relate to the same quarter.
    """
    now = datetime.now(timezone.utc)
    events_by_key: dict[str, EarningsEvent] = {}

    for filing in filings:
        derive_period_fields(filing, issuer)
        filing.first_detected_at = filing.first_detected_at or now
        filing.last_updated_at = now
        filing.ticker_aliases = filing.ticker_aliases or issuer.all_tickers()
        filing.company_name = filing.company_name or issuer.legal_name

        if filing.fiscal_period_end is not None:
            key = f"{issuer.canonical_issuer_id}:{filing.fiscal_period_end.isoformat()}"
        else:
            key = f"{issuer.canonical_issuer_id}:UNMATCHED:{filing.dedupe_key()}"

        if key not in events_by_key:
            events_by_key[key] = EarningsEvent(
                issuer_id=issuer.canonical_issuer_id,
                period_end_date=filing.fiscal_period_end or filing.filed_at.date(),
                fiscal_quarter=filing.fiscal_quarter,
                fiscal_year=filing.fiscal_year or filing.filed_at.year,
                fiscal_period_label=filing.fiscal_period_label or "UNKNOWN",
                first_detected_at=now,
                last_updated_at=now,
            )
        events_by_key[key].filings.append(filing)

    return list(events_by_key.values())


# --- Amendment detection -----------------------------------------------------


def find_amended_filing(event: EarningsEvent, candidate: Filing) -> Optional[Filing]:
    """If `candidate` is an amendment (form ends in "/A") that supersedes an
    existing, non-amendment filing of the same type already on the event,
    return that original filing. Otherwise None."""
    if not candidate.is_amendment:
        return None
    for existing in event.filings:
        if existing.filing_type == candidate.filing_type and existing.dedupe_key() != candidate.dedupe_key():
            return existing
    return None


def filings_differ_materially(original_text: str, amended_text: str) -> bool:
    """True if the set of significant numbers in the amended document text
    differs from the original -- i.e. the amendment changed a figure, not
    just formatting/typos/legal boilerplate."""
    return extract_significant_numbers(original_text) != extract_significant_numbers(amended_text)


# --- Merging into persisted state -------------------------------------------


def merge_into_state(store: StateStore, issuer: Issuer, new_events: list[EarningsEvent]) -> list[EarningsEvent]:
    """Merge newly-grouped events with any existing persisted event for the
    same (issuer, period_end_date), returning every event that gained a new
    filing (i.e. is worth a downstream processing pass), tagged with the
    freshly-arrived filings on `event.filings` unchanged from `new_events`
    (callers should re-fetch via `store.get_event` for the full history if
    needed; the returned objects already contain the merged filing list).
    """
    now = datetime.now(timezone.utc)
    changed: list[EarningsEvent] = []

    for incoming in new_events:
        existing = store.get_event(issuer.canonical_issuer_id, incoming.period_end_date.isoformat())

        if existing is None:
            incoming.status = EarningsEventStatus.DETECTED
            store.upsert_event(incoming)
            changed.append(incoming)
            continue

        existing_keys = {f.dedupe_key() for f in existing.filings}
        new_filings = [f for f in incoming.filings if f.dedupe_key() not in existing_keys]
        if not new_filings:
            continue

        existing.filings.extend(new_filings)
        existing.last_updated_at = now
        # Status transitions (including amendment/correction handling) are
        # decided explicitly by main.py via derive_pregeneration_status and
        # the amendment-materiality check, not implicitly here.
        store.upsert_event(existing)
        changed.append(existing)

    return changed


def derive_pregeneration_status(event: EarningsEvent, issuer: Issuer, is_new: bool) -> EarningsEventStatus:
    """Compute the event's status based purely on what documents are
    currently attached.

    Statuses that represent a completed, terminal action (a full report
    already sent, a validation failure awaiting `regenerate`, a correction,
    or a manual close) are never recomputed here -- main.py owns those
    transitions explicitly. FLASH_SENT is the one exception that must
    still move *forward*: once the periodic filing (10-Q/10-K/etc.) shows
    up after a flash already went out, the event needs to progress to
    FILING_COMPLETE so the full report gets generated. But absent a new
    periodic filing, FLASH_SENT must never be recomputed back down to
    FLASH_READY -- that would silently re-trigger a duplicate flash send
    every time an unrelated filing (e.g. a transcript) attaches to the
    event.
    """
    if event.status in (
        EarningsEventStatus.FULL_REPORT_SENT,
        EarningsEventStatus.VALIDATION_FAILED,
        EarningsEventStatus.CORRECTED,
        EarningsEventStatus.CLOSED,
    ):
        return event.status

    if event.has_periodic_filing():
        transcript_expected = bool(issuer.ir_url)
        from src.models import FilingType

        if transcript_expected and not event.has_filing_type(FilingType.TRANSCRIPT):
            return EarningsEventStatus.TRANSCRIPT_PENDING
        return EarningsEventStatus.FILING_COMPLETE

    if event.status == EarningsEventStatus.FLASH_SENT:
        return EarningsEventStatus.FLASH_SENT

    if event.has_earnings_release():
        return EarningsEventStatus.FLASH_READY

    return EarningsEventStatus.DETECTED if is_new else EarningsEventStatus.SOURCES_PARTIAL
