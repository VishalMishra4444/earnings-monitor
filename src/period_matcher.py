"""Matches newly-discovered filings to a fiscal-period earnings event.

Because an issuer can surface the same earnings event through multiple
sources (SEC 8-K, IR press release, foreign regulator filing) and multiple
ticker aliases, this module is what guarantees "one report per earnings
event" regardless of how many raw filings fed into it: everything is keyed
by (canonical issuer_id, fiscal_period_label), never by ticker or source.
"""
from __future__ import annotations

from src.filing_classifier import extract_fiscal_period_label
from src.models import EarningsEvent, EarningsEventStatus, Filing
from src.state_manager import StateStore


def group_filings_into_events(issuer_id: str, filings: list[Filing]) -> list[EarningsEvent]:
    """Group a batch of filings for one issuer into per-period events.

    Filings with no extractable period label are grouped by filed_at date so
    they are not silently dropped, on the assumption a same-day cluster of
    filings usually corresponds to a single event.
    """
    events_by_period: dict[str, EarningsEvent] = {}

    for filing in filings:
        period_label = extract_fiscal_period_label(
            filing.title, fallback_date=filing.filed_at.date()
        )
        if period_label is None:
            period_label = f"UNDATED-{filing.filed_at.date().isoformat()}"

        filing.fiscal_period_label = period_label
        if period_label not in events_by_period:
            events_by_period[period_label] = EarningsEvent(
                issuer_id=issuer_id,
                fiscal_period_label=period_label,
                fiscal_period_end=filing.fiscal_period_end,
            )
        events_by_period[period_label].filings.append(filing)

    return list(events_by_period.values())


def merge_into_state(store: StateStore, new_events: list[EarningsEvent]) -> list[EarningsEvent]:
    """Merge newly-grouped events with any existing persisted event for the
    same (issuer, period), returning only events that gained new filings
    (i.e. events actually worth (re)processing downstream).
    """
    changed: list[EarningsEvent] = []

    for event in new_events:
        existing = store.get_event(event.issuer_id, event.fiscal_period_label)
        if existing is None:
            store.upsert_event(event)
            changed.append(event)
            continue

        existing_keys = {f.dedupe_key() for f in existing.filings}
        new_filings = [f for f in event.filings if f.dedupe_key() not in existing_keys]
        if not new_filings:
            continue

        existing.filings.extend(new_filings)
        if existing.status in (EarningsEventStatus.REPORT_SENT,):
            # A late-arriving filing after the report already went out should
            # not silently re-trigger a send; downstream code decides whether
            # a correction/supplement is warranted.
            pass
        else:
            existing.status = EarningsEventStatus.FILING_DETECTED
        store.upsert_event(existing)
        changed.append(existing)

    return changed
