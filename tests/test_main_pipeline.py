"""End-to-end tests of src/main.py's orchestration against fake source
clients, covering the pipeline-level dedup/state-machine guarantees that
unit tests of individual modules can't exercise on their own:

- a workflow running twice must not double-process or double-send
- a document re-hosted at a new URL with identical content must not be
  treated as a new document
- an amendment only triggers a correction notification when it materially
  changes a figure
- a transcript that arrives after the full report was already sent must
  attach silently, without triggering a duplicate send
- ticker aliases (e.g. a primary/OTC pair) can never be double-processed,
  because every source is queried once per canonical issuer, never per
  raw ticker
- digests are exactly-once, recover from an SMTP failure, and recover
  across an application restart
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import respx

import src.main as main_module
from src import digest_builder
from src.configuration import Settings
from src.models import (
    ActiveStatus,
    DeliveryStatus,
    EarningsEventStatus,
    Filing,
    FilingType,
    Issuer,
    IssuerType,
    ReportValidationResult,
    SecurityType,
)
from src.state_manager import SqliteStateStore


class FakeSecClient:
    def __init__(self, filings: list[Filing]) -> None:
        self.filings = list(filings)
        self.call_count = 0

    def get_recent_filings(self, issuer):
        self.call_count += 1
        return list(self.filings)

    def get_filing_exhibits(self, issuer, filing):
        return []

    def close(self):
        pass


class FakeForeignClient:
    def get_recent_filings(self, issuer):
        return []

    def close(self):
        pass


class FakeIrMonitor:
    def find_earnings_announcements(self, issuer):
        return []

    def close(self):
        pass


class FakeTranscriptMonitor:
    def __init__(self, transcript: Filing | None = None) -> None:
        self.transcript = transcript
        self.call_count = 0

    def find_transcript(self, issuer, event):
        self.call_count += 1
        return self.transcript


class FakeGenerator:
    def __init__(self) -> None:
        self.call_count = 0

    def generate(self, issuer, event, source_documents, kind=None):
        self.call_count += 1
        markdown = f"# Generated report ({kind})"
        if kind == "full_earnings_report":
            event.full_report_markdown = markdown
        else:
            event.flash_report_markdown = markdown
        return markdown


class FakeValidator:
    def validate(self, report_markdown, source_documents):
        return ReportValidationResult(passed=True, issues=[])


class FakeNotifier:
    """Stands in for NotificationService: records every digest send attempt
    (subject/text/html/recipients) instead of touching real SMTP. Set
    `fail_next` to make the next `send_digest_email` call raise, simulating
    an SMTP failure."""

    def __init__(self) -> None:
        self.digests_sent: list[tuple[str, str, str, list[str]]] = []
        self.fail_next: bool = False

    def send_digest_email(self, subject, text_body, html_body, recipients):
        if self.fail_next:
            self.fail_next = False
            raise ConnectionError("simulated SMTP failure")
        self.digests_sent.append((subject, text_body, html_body, recipients))

    def send_test_email(self, recipients):
        pass


class FakeRegistry:
    """Minimal stand-in for IssuerRegistry: maps canonical_issuer_id -> Issuer
    for the fixed set of issuers a test constructs, with no YAML involved."""

    def __init__(self, issuers: list[Issuer]) -> None:
        self._by_id = {i.canonical_issuer_id: i for i in issuers}

    def get_issuer(self, issuer_id: str) -> Issuer:
        return self._by_id[issuer_id]

    def monitored_issuers(self) -> list[Issuer]:
        return list(self._by_id.values())


def make_issuer(**overrides) -> Issuer:
    defaults = dict(
        canonical_issuer_id="ACME",
        legal_name="Acme, Inc.",
        primary_ticker="ACME",
        aliases=["ACMEOTC"],
        exchange="Nasdaq",
        country_of_incorporation="United States (Delaware)",
        reporting_jurisdiction="US / SEC",
        sec_cik="1234567",
        issuer_type=IssuerType.DOMESTIC,
        active_status=ActiveStatus.ACTIVE,
        security_type=SecurityType.COMMON_STOCK,
        ir_url=None,
    )
    defaults.update(overrides)
    return Issuer(**defaults)


def build_ctx(
    tmp_path: Path,
    sec_client,
    transcript_monitor: FakeTranscriptMonitor | None = None,
    issuers: list[Issuer] | None = None,
    database_path: Path | None = None,
):
    settings = Settings(
        database_path=database_path or (tmp_path / "state.db"),
        source_cache_dir=tmp_path / "cache",
        output_reports_dir=tmp_path / "reports",
        log_dir=tmp_path / "logs",
        email_to="research@example.com",
    )
    settings.ensure_directories()
    store = SqliteStateStore(settings.database_path)
    notifier = FakeNotifier()
    generator = FakeGenerator()
    ctx = main_module.PipelineContext(
        settings=settings,
        registry=FakeRegistry(issuers or []),
        store=store,
        sec_client=sec_client,
        foreign_client=FakeForeignClient(),
        ir_monitor=FakeIrMonitor(),
        transcript_monitor=transcript_monitor or FakeTranscriptMonitor(),
        generator=generator,
        validator=FakeValidator(),
        notifier=notifier,
        http_client=httpx.Client(),
    )
    return ctx, notifier, generator


def make_filing(**overrides) -> Filing:
    defaults = dict(
        issuer_id="ACME",
        source="sec",
        filing_type=FilingType.FORM_8K,
        filing_form="8-K",
        title="Results of Operations and Financial Condition",
        url="https://example.com/8k.htm",
        accession_number="0001-26-000001",
        items=["2.02"],
        filed_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
        fiscal_period_end=date(2026, 3, 31),
        is_earnings_related=True,
    )
    defaults.update(overrides)
    return Filing(**defaults)


# --- Duplicate workflow run ----------------------------------------------


@respx.mock
def test_running_check_twice_does_not_double_send(tmp_path):
    route = respx.get("https://example.com/8k.htm").mock(
        return_value=httpx.Response(200, content=b"<html>Revenue was $10,000,000.</html>", headers={"content-type": "text/html"})
    )
    filing = make_filing()
    sec_client = FakeSecClient([filing])
    ctx, notifier, generator = build_ctx(tmp_path, sec_client)
    issuer = make_issuer()

    main_module.process_issuer(ctx, issuer)
    main_module.process_issuer(ctx, issuer)  # simulate the workflow running again

    assert sec_client.call_count == 2  # polling itself always happens
    assert route.call_count == 1  # but the document is only ever fetched once
    assert generator.call_count == 1  # and the report is only ever generated once

    event = ctx.store.get_event("ACME", "2026-03-31")
    assert event.status == EarningsEventStatus.FLASH_SENT
    assert event.delivery_status == DeliveryStatus.READY_FOR_DIGEST  # queued for the next digest, not emailed yet
    assert notifier.digests_sent == []  # no email has gone out -- only a digest send does that


# --- Source URL changed but content identical -----------------------------


@respx.mock
def test_source_url_change_with_identical_content_is_not_treated_as_new(tmp_path):
    content = b"<html>Q1 2026 results: revenue of $10,000,000.</html>"
    respx.get("https://example.com/press/v1").mock(
        return_value=httpx.Response(200, content=content, headers={"content-type": "text/html"})
    )
    respx.get("https://example.com/press/v2").mock(
        return_value=httpx.Response(200, content=content, headers={"content-type": "text/html"})
    )
    ctx, _, _ = build_ctx(tmp_path, FakeSecClient([]))
    issuer = make_issuer()

    filing_v1 = make_filing(
        source="ir_page", filing_type=FilingType.PRESS_RELEASE, filing_form=None, accession_number=None,
        items=[], url="https://example.com/press/v1",
    )
    kept_v1, _ = main_module._dedupe_against_state(ctx, issuer, [filing_v1])
    assert len(kept_v1) == 1

    # Same underlying press release, re-hosted at a new URL (e.g. a CMS
    # migration), with byte-identical content.
    filing_v2 = make_filing(
        source="ir_page", filing_type=FilingType.PRESS_RELEASE, filing_form=None, accession_number=None,
        items=[], url="https://example.com/press/v2",
    )
    kept_v2, _ = main_module._dedupe_against_state(ctx, issuer, [filing_v2])

    assert kept_v2 == []  # must not be treated as a new/second document


# --- Amendment materiality gating for corrections --------------------------


@respx.mock
def test_material_amendment_after_delivery_triggers_correction(tmp_path):
    """An amendment that materially changes a figure only produces a
    correction if the original was already delivered in a digest -- if it
    hadn't gone out yet, the fix belongs in the still-pending report, not
    a separate correction (see the next test)."""
    respx.get("https://example.com/10q_original.htm").mock(
        return_value=httpx.Response(200, content=b"<html>Revenue was $10,000,000 for the quarter.</html>", headers={"content-type": "text/html"})
    )
    respx.get("https://example.com/10q_amended.htm").mock(
        return_value=httpx.Response(200, content=b"<html>Revenue was $12,500,000 for the quarter.</html>", headers={"content-type": "text/html"})
    )
    original = make_filing(
        filing_type=FilingType.FORM_10Q, filing_form="10-Q", url="https://example.com/10q_original.htm",
        accession_number="0001-26-000010", items=[],
    )
    sec_client = FakeSecClient([original])
    issuer = make_issuer()
    ctx, notifier, generator = build_ctx(tmp_path, sec_client, issuers=[issuer])

    main_module.process_issuer(ctx, issuer)
    event = ctx.store.get_event("ACME", "2026-03-31")
    assert event.status == EarningsEventStatus.FULL_REPORT_SENT
    assert event.delivery_status == DeliveryStatus.READY_FOR_DIGEST

    # A digest actually goes out, delivering the original report.
    digest_time = datetime(2026, 5, 2, 10, 0, tzinfo=timezone.utc)
    assert main_module.maybe_send_digest(ctx, digest_time, force=True) is True
    assert len(notifier.digests_sent) == 1
    event = ctx.store.get_event("ACME", "2026-03-31")
    assert event.delivery_status == DeliveryStatus.DELIVERED

    amendment = make_filing(
        filing_type=FilingType.FORM_10Q, filing_form="10-Q/A", url="https://example.com/10q_amended.htm",
        accession_number="0001-26-000011", items=[],
    )
    sec_client.filings.append(amendment)
    main_module.process_issuer(ctx, issuer)

    event = ctx.store.get_event("ACME", "2026-03-31")
    assert event.status == EarningsEventStatus.CORRECTED
    assert event.delivery_status == DeliveryStatus.CORRECTED
    assert len(event.correction_notes) == 1
    assert generator.call_count == 1  # the report itself is not silently regenerated for a post-delivery correction

    # The correction goes out in the next digest, and only the correction.
    next_digest_time = digest_time + timedelta(hours=12)
    assert main_module.maybe_send_digest(ctx, next_digest_time, force=True) is True
    assert len(notifier.digests_sent) == 2
    event = ctx.store.get_event("ACME", "2026-03-31")
    assert event.delivery_status == DeliveryStatus.DELIVERED  # redelivered, and only once


@respx.mock
def test_immaterial_amendment_does_not_trigger_correction(tmp_path):
    respx.get("https://example.com/10q_original.htm").mock(
        return_value=httpx.Response(200, content=b"<html>Revenue was $10,000,000 for the quater.</html>", headers={"content-type": "text/html"})
    )
    respx.get("https://example.com/10q_amended.htm").mock(
        return_value=httpx.Response(200, content=b"<html>Revenue was $10,000,000 for the quarter.</html>", headers={"content-type": "text/html"})
    )
    original = make_filing(
        filing_type=FilingType.FORM_10Q, filing_form="10-Q", url="https://example.com/10q_original.htm",
        accession_number="0002-26-000010", items=[],
    )
    sec_client = FakeSecClient([original])
    issuer = make_issuer(canonical_issuer_id="ACME2", primary_ticker="ACME2")
    ctx, notifier, _ = build_ctx(tmp_path, sec_client, issuers=[issuer])

    main_module.process_issuer(ctx, issuer)
    digest_time = datetime(2026, 5, 2, 10, 0, tzinfo=timezone.utc)
    main_module.maybe_send_digest(ctx, digest_time, force=True)  # deliver the original

    amendment = make_filing(
        filing_type=FilingType.FORM_10Q, filing_form="10-Q/A", url="https://example.com/10q_amended.htm",
        accession_number="0002-26-000011", items=[],
    )
    sec_client.filings.append(amendment)
    main_module.process_issuer(ctx, issuer)

    event = ctx.store.get_event("ACME2", "2026-03-31")
    assert event.status != EarningsEventStatus.CORRECTED  # a typo-only correction is not material
    assert event.delivery_status == DeliveryStatus.DELIVERED  # stays delivered, no re-send triggered
    assert len(notifier.digests_sent) == 1  # only the original digest went out


@respx.mock
def test_material_amendment_before_delivery_regenerates_instead_of_correcting(tmp_path):
    """If a material amendment arrives while the report is still only
    READY_FOR_DIGEST (nothing emailed yet), the fix must land in the
    still-pending report -- not as a separate correction, since nothing
    wrong has reached the user yet."""
    respx.get("https://example.com/10q_original.htm").mock(
        return_value=httpx.Response(200, content=b"<html>Revenue was $10,000,000 for the quarter.</html>", headers={"content-type": "text/html"})
    )
    respx.get("https://example.com/10q_amended.htm").mock(
        return_value=httpx.Response(200, content=b"<html>Revenue was $12,500,000 for the quarter.</html>", headers={"content-type": "text/html"})
    )
    original = make_filing(
        filing_type=FilingType.FORM_10Q, filing_form="10-Q", url="https://example.com/10q_original.htm",
        accession_number="0004-26-000010", items=[],
    )
    sec_client = FakeSecClient([original])
    issuer = make_issuer(canonical_issuer_id="ACME4", primary_ticker="ACME4")
    ctx, notifier, generator = build_ctx(tmp_path, sec_client, issuers=[issuer])

    main_module.process_issuer(ctx, issuer)
    event = ctx.store.get_event("ACME4", "2026-03-31")
    assert event.delivery_status == DeliveryStatus.READY_FOR_DIGEST  # not delivered yet

    amendment = make_filing(
        filing_type=FilingType.FORM_10Q, filing_form="10-Q/A", url="https://example.com/10q_amended.htm",
        accession_number="0004-26-000011", items=[],
    )
    sec_client.filings.append(amendment)
    main_module.process_issuer(ctx, issuer)

    event = ctx.store.get_event("ACME4", "2026-03-31")
    assert event.status != EarningsEventStatus.CORRECTED
    assert event.correction_notes == []
    assert event.delivery_status == DeliveryStatus.READY_FOR_DIGEST  # still queued, now with corrected figures
    assert generator.call_count == 2  # regenerated once to pick up the amended figure
    assert notifier.digests_sent == []  # nothing has been emailed at all yet


# --- Delayed transcript attaches silently, without a duplicate send --------


@respx.mock
def test_delayed_transcript_attaches_without_resending(tmp_path):
    respx.get("https://example.com/10q.htm").mock(
        return_value=httpx.Response(200, content=b"<html>Revenue was $10,000,000.</html>", headers={"content-type": "text/html"})
    )
    filing = make_filing(
        filing_type=FilingType.FORM_10Q, filing_form="10-Q", url="https://example.com/10q.htm",
        accession_number="0003-26-000010", items=[],
    )
    sec_client = FakeSecClient([filing])
    transcript_monitor = FakeTranscriptMonitor(transcript=None)
    issuer = make_issuer(canonical_issuer_id="ACME3", primary_ticker="ACME3", ir_url="https://ir.acme3.example.com")
    ctx, notifier, generator = build_ctx(tmp_path, sec_client, transcript_monitor=transcript_monitor, issuers=[issuer])

    main_module.process_issuer(ctx, issuer)  # transcript not available yet
    assert generator.call_count == 1

    stored = ctx.store.get_event("ACME3", "2026-03-31")
    assert stored.status == EarningsEventStatus.FULL_REPORT_SENT
    assert stored.delivery_status == DeliveryStatus.READY_FOR_DIGEST
    assert not any(f.filing_type == FilingType.TRANSCRIPT for f in stored.filings)

    # Later cycle: transcript becomes available. No new SEC filing arrives.
    transcript_monitor.transcript = Filing(
        issuer_id="ACME3", source="ir_page", filing_type=FilingType.TRANSCRIPT,
        title="Q1 FY2026 Earnings Call Transcript", url="https://ir.acme3.example.com/transcript-q1",
        filed_at=datetime(2026, 5, 2, tzinfo=timezone.utc), fiscal_period_end=date(2026, 3, 31),
    )
    main_module.process_issuer(ctx, issuer)

    assert generator.call_count == 1  # still just one generation -- no duplicate report
    assert notifier.digests_sent == []  # and definitely no email at this stage
    updated = ctx.store.get_event("ACME3", "2026-03-31")
    assert any(f.filing_type == FilingType.TRANSCRIPT for f in updated.filings)


# --- Ticker aliases (primary/OTC) can never be double-processed -----------


def test_alias_ticker_and_primary_ticker_resolve_to_the_identical_issuer_object(tmp_path):
    from src.issuer_registry import IssuerRegistry
    import yaml

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "companies.yaml").write_text(
        yaml.safe_dump(
            {
                "issuers": [
                    {
                        "canonical_issuer_id": "DRT",
                        "legal_name": "DIRTT Environmental Solutions Ltd.",
                        "primary_ticker": "DRT",
                        "aliases": ["DRTTF"],
                        "exchange": "TSX",
                        "country_of_incorporation": "Canada",
                        "reporting_jurisdiction": "US / SEC",
                        "sec_cik": "1340476",
                        "issuer_type": "domestic",
                        "active_status": "active",
                        "security_type": "common_stock",
                        "monitoring_enabled": True,
                    }
                ]
            }
        )
    )
    (config_dir / "unresolved_tickers.yaml").write_text(yaml.safe_dump({"unresolved": []}))

    registry = IssuerRegistry.load(config_dir)

    primary = registry.resolve_ticker("DRT")
    alias = registry.resolve_ticker("DRTTF")

    assert primary is alias  # identical object: structurally impossible to double-process
    assert [i.canonical_issuer_id for i in registry.monitored_issuers()] == ["DRT"]


# --- Digest scheduling (6am/6pm America/New_York) ---------------------------


def test_maybe_send_digest_sends_once_per_due_slot_not_on_every_call(tmp_path):
    ctx, notifier, _ = build_ctx(tmp_path, FakeSecClient([]))

    first_call_at = datetime(2026, 3, 9, 11, 0, tzinfo=timezone.utc)  # ~6:00am ET
    assert main_module.maybe_send_digest(ctx, first_call_at) is True
    assert len(notifier.digests_sent) == 1

    # A second invocation a few minutes later (e.g. the next 15-min tick)
    # for the same slot must not send another digest.
    second_call_at = first_call_at + timedelta(minutes=15)
    assert main_module.maybe_send_digest(ctx, second_call_at) is False
    assert len(notifier.digests_sent) == 1


def test_maybe_send_digest_sends_again_once_the_next_slot_arrives(tmp_path):
    ctx, notifier, _ = build_ctx(tmp_path, FakeSecClient([]))

    morning = datetime(2026, 3, 9, 11, 0, tzinfo=timezone.utc)  # ~6:00am ET
    main_module.maybe_send_digest(ctx, morning)
    assert len(notifier.digests_sent) == 1

    evening = datetime(2026, 3, 9, 23, 0, tzinfo=timezone.utc)  # ~6:00pm ET
    assert main_module.maybe_send_digest(ctx, evening) is True
    assert len(notifier.digests_sent) == 2


def test_maybe_send_digest_sends_no_updates_email_when_nothing_pending(tmp_path):
    ctx, notifier, _ = build_ctx(tmp_path, FakeSecClient([]))

    main_module.maybe_send_digest(ctx, datetime(2026, 3, 9, 11, 0, tzinfo=timezone.utc), force=True)

    assert len(notifier.digests_sent) == 1
    subject, text_body, _, _ = notifier.digests_sent[0]
    assert subject == digest_builder.NO_UPDATES_SUBJECT
    assert digest_builder.NO_UPDATES_BODY in text_body


# --- Digest delivery: exactly-once, SMTP-failure recovery, restart recovery -


@respx.mock
def test_digest_delivers_event_exactly_once(tmp_path):
    """An event delivered in one digest must never appear in a later one,
    even though the delivery-status query would otherwise keep matching it
    if we forgot to flip it to DELIVERED."""
    respx.get("https://example.com/8k.htm").mock(
        return_value=httpx.Response(200, content=b"<html>Revenue was $10,000,000.</html>", headers={"content-type": "text/html"})
    )
    issuer = make_issuer()
    ctx, notifier, _ = build_ctx(tmp_path, FakeSecClient([make_filing()]), issuers=[issuer])
    main_module.process_issuer(ctx, issuer)

    morning = datetime(2026, 5, 2, 10, 0, tzinfo=timezone.utc)
    assert main_module.maybe_send_digest(ctx, morning, force=True) is True
    assert len(notifier.digests_sent) == 1
    _, first_text, _, _ = notifier.digests_sent[0]
    assert "Acme, Inc." in first_text

    event = ctx.store.get_event("ACME", "2026-03-31")
    assert event.delivery_status == DeliveryStatus.DELIVERED
    assert event.digest_id == morning.isoformat()

    # Next slot: nothing new happened, so this must be a "no updates" digest,
    # not a repeat of the same event.
    evening = morning + timedelta(hours=12)
    assert main_module.maybe_send_digest(ctx, evening, force=True) is True
    assert len(notifier.digests_sent) == 2
    subject, text_body, _, _ = notifier.digests_sent[1]
    assert subject == digest_builder.NO_UPDATES_SUBJECT
    assert "Acme, Inc." not in text_body


@respx.mock
def test_digest_recovers_after_smtp_failure(tmp_path):
    """If sending fails, the event must stay pending (not DELIVERED) and the
    digest checkpoint must not advance, so the very next check retries --
    rather than the event being silently lost or double-counted."""
    respx.get("https://example.com/8k.htm").mock(
        return_value=httpx.Response(200, content=b"<html>Revenue was $10,000,000.</html>", headers={"content-type": "text/html"})
    )
    issuer = make_issuer()
    ctx, notifier, _ = build_ctx(tmp_path, FakeSecClient([make_filing()]), issuers=[issuer])
    main_module.process_issuer(ctx, issuer)

    notifier.fail_next = True
    slot = datetime(2026, 5, 2, 10, 0, tzinfo=timezone.utc)
    assert main_module.maybe_send_digest(ctx, slot, force=True) is False
    assert notifier.digests_sent == []

    event = ctx.store.get_event("ACME", "2026-03-31")
    assert event.delivery_status == DeliveryStatus.READY_FOR_DIGEST  # not marked delivered
    history = ctx.store.list_digest_history()
    assert history and history[-1][3] == "FAILED"

    # A retry a few minutes later (next check tick, same slot) succeeds and
    # delivers the very same event -- nothing was lost.
    retry_at = slot + timedelta(minutes=15)
    assert main_module.maybe_send_digest(ctx, retry_at, force=True) is True
    assert len(notifier.digests_sent) == 1
    event = ctx.store.get_event("ACME", "2026-03-31")
    assert event.delivery_status == DeliveryStatus.DELIVERED


@respx.mock
def test_digest_recovers_after_application_restart(tmp_path):
    """A READY_FOR_DIGEST event persisted before a simulated restart (a
    fresh PipelineContext built against the same database file) must still
    be picked up by the next digest -- delivery state lives in SQLite, not
    in memory."""
    respx.get("https://example.com/8k.htm").mock(
        return_value=httpx.Response(200, content=b"<html>Revenue was $10,000,000.</html>", headers={"content-type": "text/html"})
    )
    issuer = make_issuer()
    db_path = tmp_path / "state.db"
    ctx, _, _ = build_ctx(tmp_path, FakeSecClient([make_filing()]), issuers=[issuer], database_path=db_path)
    main_module.process_issuer(ctx, issuer)
    ctx.store.close()  # simulate the process exiting before a digest ever ran

    # "Restart": a brand-new context against the same database file.
    ctx2, notifier2, _ = build_ctx(tmp_path, FakeSecClient([]), issuers=[issuer], database_path=db_path)
    event = ctx2.store.get_event("ACME", "2026-03-31")
    assert event.delivery_status == DeliveryStatus.READY_FOR_DIGEST  # survived the restart

    assert main_module.maybe_send_digest(ctx2, datetime(2026, 5, 2, 10, 0, tzinfo=timezone.utc), force=True) is True
    assert len(notifier2.digests_sent) == 1
    delivered = ctx2.store.get_event("ACME", "2026-03-31")
    assert delivered.delivery_status == DeliveryStatus.DELIVERED


def test_digest_checkpoint_survives_restart_and_catches_up_a_missed_slot(tmp_path):
    """The scheduler checkpoint itself (not just event state) is durable:
    a slot missed because the process was down gets caught up on the next
    invocation after restart, rather than silently skipped."""
    db_path = tmp_path / "state.db"
    ctx, notifier, _ = build_ctx(tmp_path, FakeSecClient([]), database_path=db_path)

    morning = datetime(2026, 3, 9, 11, 0, tzinfo=timezone.utc)  # ~6:00am ET
    assert main_module.maybe_send_digest(ctx, morning) is True
    ctx.store.close()  # process exits; the 6pm slot is about to be missed entirely

    # "Restart" long after the 6pm slot passed (simulating downtime).
    ctx2, notifier2, _ = build_ctx(tmp_path, FakeSecClient([]), database_path=db_path)
    late = datetime(2026, 3, 10, 2, 0, tzinfo=timezone.utc)  # well after 6pm ET, before next 6am
    assert main_module.maybe_send_digest(ctx2, late) is True  # missed slot caught up, not skipped
    assert len(notifier2.digests_sent) == 1
