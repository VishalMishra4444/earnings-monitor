from datetime import date, datetime, timezone

from src.digest_builder import NO_UPDATES_BODY, NO_UPDATES_SUBJECT, build_digest, build_no_updates_digest
from src.models import (
    ActiveStatus,
    DeliveryStatus,
    EarningsEvent,
    EarningsEventStatus,
    Filing,
    FilingType,
    Issuer,
    IssuerType,
    SecurityType,
)

NOW = datetime(2026, 8, 5, 10, 0, tzinfo=timezone.utc)


def make_issuer(**overrides) -> Issuer:
    defaults = dict(
        canonical_issuer_id="ACME",
        legal_name="Acme, Inc.",
        primary_ticker="ACME",
        exchange="Nasdaq",
        country_of_incorporation="United States (Delaware)",
        reporting_jurisdiction="US / SEC",
        issuer_type=IssuerType.DOMESTIC,
        active_status=ActiveStatus.ACTIVE,
        security_type=SecurityType.COMMON_STOCK,
    )
    defaults.update(overrides)
    return Issuer(**defaults)


def make_event(**overrides) -> EarningsEvent:
    defaults = dict(
        issuer_id="ACME",
        period_end_date=date(2026, 6, 30),
        fiscal_year=2026,
        fiscal_quarter=2,
        fiscal_period_label="Q2 FY2026",
        full_report_markdown="## Executive summary\nRevenue was $10,000,000, up from $8,000,000.",
        delivery_status=DeliveryStatus.READY_FOR_DIGEST,
        status=EarningsEventStatus.FULL_REPORT_SENT,
        filings=[
            Filing(
                issuer_id="ACME", source="sec", filing_type=FilingType.FORM_10Q, title="Q2 10-Q",
                url="https://example.com/10q.htm", filed_at=datetime(2026, 8, 4, tzinfo=timezone.utc),
            )
        ],
    )
    defaults.update(overrides)
    return EarningsEvent(**defaults)


def test_no_updates_digest_has_expected_subject_and_body():
    content = build_no_updates_digest(NOW)
    assert content.subject == NO_UPDATES_SUBJECT
    assert NO_UPDATES_BODY in content.text_body
    assert NO_UPDATES_BODY in content.html_body


def test_no_updates_digest_uses_en_dash_subject_exactly():
    # The spec is explicit about this exact string.
    assert build_no_updates_digest(NOW).subject == "Earnings Monitor Digest – No New Updates"


def test_build_digest_lists_companies_with_and_without_updates():
    updated_issuer = make_issuer()
    quiet_issuer = make_issuer(canonical_issuer_id="OTHER", legal_name="Other Corp.", primary_ticker="OTHR")
    event = make_event()

    content = build_digest([updated_issuer, quiet_issuer], [(updated_issuer, event)], NOW)

    assert "Acme, Inc. (ACME)" in content.text_body
    assert "Other Corp. (OTHR)" in content.text_body
    assert "Companies with updates (1)" in content.text_body
    assert "Companies with no updates (1)" in content.text_body


def test_build_digest_includes_ai_summary_and_filing_links():
    issuer = make_issuer()
    event = make_event()

    content = build_digest([issuer], [(issuer, event)], NOW)

    assert "Revenue was $10,000,000" in content.text_body
    assert "https://example.com/10q.htm" in content.text_body
    assert "https://example.com/10q.htm" in content.html_body
    assert "Q2 FY2026" in content.text_body


def test_build_digest_labels_full_report_vs_flash_vs_correction():
    issuer = make_issuer()

    full_report_event = make_event()
    assert "Full Earnings Report" in build_digest([issuer], [(issuer, full_report_event)], NOW).text_body

    flash_event = make_event(full_report_markdown=None, flash_report_markdown="# Flash summary")
    assert "Earnings Flash" in build_digest([issuer], [(issuer, flash_event)], NOW).text_body

    corrected_event = make_event(
        delivery_status=DeliveryStatus.CORRECTED,
        correction_notes=["Revenue restated from $10M to $11M."],
    )
    corrected_content = build_digest([issuer], [(issuer, corrected_event)], NOW)
    assert "Correction" in corrected_content.text_body
    assert "Revenue restated from $10M to $11M." in corrected_content.text_body


def test_build_digest_subject_has_no_new_updates_variant_only_when_empty():
    issuer = make_issuer()
    event = make_event()
    with_updates = build_digest([issuer], [(issuer, event)], NOW)
    assert with_updates.subject != NO_UPDATES_SUBJECT
    assert "Earnings Monitor Digest" in with_updates.subject
