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
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import respx

import src.main as main_module
from src.configuration import Settings
from src.models import (
    ActiveStatus,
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
    def __init__(self) -> None:
        self.flash_sent: list[str] = []
        self.full_sent: list[str] = []
        self.corrections: list[tuple[str, str]] = []
        self.digests_sent: int = 0

    def send_flash(self, issuer, event, recipients):
        self.flash_sent.append(event.event_key())

    def send_full_report(self, issuer, event, recipients):
        self.full_sent.append(event.event_key())

    def send_correction(self, issuer, event, recipients, correction_summary):
        self.corrections.append((event.event_key(), correction_summary))

    def send_digest(self, recipients, now=None):
        self.digests_sent += 1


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


def build_ctx(tmp_path: Path, sec_client, transcript_monitor: FakeTranscriptMonitor | None = None):
    settings = Settings(
        database_path=tmp_path / "state.db",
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
        registry=None,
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
    assert notifier.flash_sent == ["ACME:2026-03-31"]  # sent exactly once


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
def test_material_amendment_triggers_correction(tmp_path):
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
    ctx, notifier, _ = build_ctx(tmp_path, sec_client)
    issuer = make_issuer()

    main_module.process_issuer(ctx, issuer)
    assert notifier.full_sent == ["ACME:2026-03-31"]
    assert notifier.corrections == []

    amendment = make_filing(
        filing_type=FilingType.FORM_10Q, filing_form="10-Q/A", url="https://example.com/10q_amended.htm",
        accession_number="0001-26-000011", items=[],
    )
    sec_client.filings.append(amendment)
    main_module.process_issuer(ctx, issuer)

    assert notifier.full_sent == ["ACME:2026-03-31"]  # no duplicate full-report send
    assert len(notifier.corrections) == 1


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
    ctx, notifier, _ = build_ctx(tmp_path, sec_client)
    issuer = make_issuer(canonical_issuer_id="ACME2", primary_ticker="ACME2")

    main_module.process_issuer(ctx, issuer)

    amendment = make_filing(
        filing_type=FilingType.FORM_10Q, filing_form="10-Q/A", url="https://example.com/10q_amended.htm",
        accession_number="0002-26-000011", items=[],
    )
    sec_client.filings.append(amendment)
    main_module.process_issuer(ctx, issuer)

    assert notifier.corrections == []  # a typo-only correction is not material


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
    ctx, notifier, _ = build_ctx(tmp_path, sec_client, transcript_monitor=transcript_monitor)
    issuer = make_issuer(canonical_issuer_id="ACME3", primary_ticker="ACME3", ir_url="https://ir.acme3.example.com")

    main_module.process_issuer(ctx, issuer)  # transcript not available yet
    assert notifier.full_sent == ["ACME3:2026-03-31"]

    stored = ctx.store.get_event("ACME3", "2026-03-31")
    assert not any(f.filing_type == FilingType.TRANSCRIPT for f in stored.filings)

    # Later cycle: transcript becomes available. No new SEC filing arrives.
    transcript_monitor.transcript = Filing(
        issuer_id="ACME3", source="ir_page", filing_type=FilingType.TRANSCRIPT,
        title="Q1 FY2026 Earnings Call Transcript", url="https://ir.acme3.example.com/transcript-q1",
        filed_at=datetime(2026, 5, 2, tzinfo=timezone.utc), fiscal_period_end=date(2026, 3, 31),
    )
    main_module.process_issuer(ctx, issuer)

    assert notifier.full_sent == ["ACME3:2026-03-31"]  # still just one send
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
    assert notifier.digests_sent == 1

    # A second invocation a few minutes later (e.g. the next 15-min tick)
    # for the same slot must not send another digest.
    second_call_at = first_call_at + timedelta(minutes=15)
    assert main_module.maybe_send_digest(ctx, second_call_at) is False
    assert notifier.digests_sent == 1


def test_maybe_send_digest_sends_again_once_the_next_slot_arrives(tmp_path):
    ctx, notifier, _ = build_ctx(tmp_path, FakeSecClient([]))

    morning = datetime(2026, 3, 9, 11, 0, tzinfo=timezone.utc)  # ~6:00am ET
    main_module.maybe_send_digest(ctx, morning)
    assert notifier.digests_sent == 1

    evening = datetime(2026, 3, 9, 23, 0, tzinfo=timezone.utc)  # ~6:00pm ET
    assert main_module.maybe_send_digest(ctx, evening) is True
    assert notifier.digests_sent == 2
