"""Domain models shared across the earnings-monitor pipeline.

All persisted or cross-module data structures live here as Pydantic models
so that validation, (de)serialization, and type checking are consistent
throughout the application.
"""
from __future__ import annotations

import enum
from datetime import date, datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ValidationStatus(str, enum.Enum):
    """Outcome of Phase 1 issuer/security validation for a single ticker."""

    VERIFIED_ACTIVE = "VERIFIED_ACTIVE"
    VERIFIED_FOREIGN = "VERIFIED_FOREIGN"
    DUPLICATE_LISTING = "DUPLICATE_LISTING"
    NON_COMMON_SECURITY = "NON_COMMON_SECURITY"
    INACTIVE_OR_DELISTED = "INACTIVE_OR_DELISTED"
    AMBIGUOUS = "AMBIGUOUS"
    NOT_FOUND = "NOT_FOUND"


class IssuerType(str, enum.Enum):
    DOMESTIC = "domestic"
    FOREIGN_PRIVATE_ISSUER = "foreign_private_issuer"
    FOREIGN_NON_SEC = "foreign_non_sec"
    UNKNOWN = "unknown"


class ActiveStatus(str, enum.Enum):
    ACTIVE = "active"
    INACTIVE = "inactive"
    DELISTED = "delisted"
    UNKNOWN = "unknown"


class SecurityType(str, enum.Enum):
    COMMON_STOCK = "common_stock"
    CLASS_SHARE = "class_share"
    ADR = "adr"
    TRUST_UNIT = "trust_unit"
    ESCROW_OR_LIQUIDATION = "escrow_or_liquidation"
    WARRANT = "warrant"
    OTHER = "other"
    UNKNOWN = "unknown"


class Issuer(BaseModel):
    """A verified, monitorable issuer, keyed by a stable canonical_issuer_id.

    One issuer may have multiple ticker aliases (e.g. a primary-exchange
    listing and an OTC alias for the same underlying company). Only one
    alias is ever treated as the primary source of truth for filings.
    """

    model_config = ConfigDict(frozen=False)

    canonical_issuer_id: str
    legal_name: str
    primary_ticker: str
    aliases: list[str] = Field(default_factory=list)
    exchange: str
    country_of_incorporation: str
    reporting_jurisdiction: str
    sec_cik: Optional[str] = None
    other_regulator_id: Optional[str] = None
    ir_url: Optional[str] = None
    filings_url: Optional[str] = None
    issuer_type: IssuerType = IssuerType.UNKNOWN
    expected_forms: list[str] = Field(default_factory=list)
    active_status: ActiveStatus = ActiveStatus.UNKNOWN
    security_type: SecurityType = SecurityType.UNKNOWN
    monitoring_enabled: bool = True
    notes: Optional[str] = None
    evidence_urls: list[str] = Field(default_factory=list)
    # Month (1-12) in which the issuer's fiscal year ends. Defaults to
    # December (calendar year), which is correct for the large majority of
    # the universe; issuers with a non-calendar fiscal year (e.g. Pro-Dex,
    # FYE June 30) override this so fiscal quarter/year labels and
    # period-end-date estimates for non-SEC sources come out correct.
    fiscal_year_end_month: int = 12

    @field_validator("sec_cik")
    @classmethod
    def _pad_cik(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        digits = value.strip().lstrip("CIK").lstrip("cik").strip()
        if not digits:
            return None
        return digits.zfill(10)

    @field_validator("fiscal_year_end_month")
    @classmethod
    def _validate_month(cls, value: int) -> int:
        if not 1 <= value <= 12:
            raise ValueError("fiscal_year_end_month must be between 1 and 12")
        return value

    def all_tickers(self) -> list[str]:
        return [self.primary_ticker, *self.aliases]


class UnresolvedTicker(BaseModel):
    """A ticker that could not be confidently validated in Phase 1."""

    raw_ticker: str
    normalized_ticker: str
    status: ValidationStatus
    reason: str
    evidence_urls: list[str] = Field(default_factory=list)
    candidate_names: list[str] = Field(default_factory=list)
    monitoring_enabled: bool = False


class ValidationRecord(BaseModel):
    """One row of the ticker validation report (verified or not)."""

    raw_ticker: str
    normalized_ticker: str
    legal_name: Optional[str] = None
    exchange: Optional[str] = None
    country: Optional[str] = None
    regulator_id: Optional[str] = None
    primary_filing_source: Optional[str] = None
    canonical_issuer_id: Optional[str] = None
    status: ValidationStatus
    monitoring_enabled: bool
    notes: str = ""


class FilingType(str, enum.Enum):
    FORM_10K = "10-K"
    FORM_10Q = "10-Q"
    FORM_8K = "8-K"
    FORM_6K = "6-K"
    FORM_40F = "40-F"
    FORM_20F = "20-F"
    ANNUAL_INFORMATION_FORM = "AIF"
    MDA = "MD&A"
    PRESS_RELEASE = "PRESS_RELEASE"
    INVESTOR_PRESENTATION = "INVESTOR_PRESENTATION"
    SUPPLEMENTAL_SCHEDULE = "SUPPLEMENTAL_SCHEDULE"
    TRANSCRIPT = "TRANSCRIPT"
    WEBCAST_LINK = "WEBCAST_LINK"
    OTHER = "OTHER"


PERIODIC_FILING_TYPES = frozenset(
    {
        FilingType.FORM_10K,
        FilingType.FORM_10Q,
        FilingType.FORM_40F,
        FilingType.FORM_20F,
        FilingType.ANNUAL_INFORMATION_FORM,
    }
)

# Form strings (as EDGAR reports them) considered amendments of a prior filing.
AMENDMENT_FORM_SUFFIX = "/A"


class Filing(BaseModel):
    """A single source document discovered for an issuer's earnings event.

    One `Filing` represents one concrete document (a filing's primary
    document, a specific exhibit, a press release, a transcript, ...) so
    that every document type called for in the earnings-event document
    collection can be tracked and deduplicated independently while still
    rolling up into a single `EarningsEvent`.
    """

    model_config = ConfigDict(frozen=False)

    issuer_id: str
    ticker_aliases: list[str] = Field(default_factory=list)
    company_name: Optional[str] = None

    source: str  # "sec", "sedar_plus", "ir_page", "other_regulator", "foreign_regulator"
    filing_type: FilingType
    filing_form: Optional[str] = None  # raw form string, e.g. "8-K", "10-Q/A"
    title: str
    url: str

    document_id: Optional[str] = None
    accession_number: Optional[str] = None
    items: list[str] = Field(default_factory=list)  # SEC 8-K/6-K item codes, e.g. ["2.02", "9.01"]

    filing_date: Optional[date] = None
    filed_at: datetime
    event_date: Optional[date] = None
    fiscal_period_end: Optional[date] = None
    fiscal_quarter: Optional[int] = None
    fiscal_year: Optional[int] = None
    fiscal_period_label: Optional[str] = None

    is_earnings_related: bool = False
    classification_reasons: list[str] = Field(default_factory=list)

    sha256_hash: Optional[str] = None
    local_cached_file_path: Optional[str] = None
    content_type: Optional[str] = None

    first_detected_at: Optional[datetime] = None
    last_updated_at: Optional[datetime] = None

    @property
    def is_amendment(self) -> bool:
        return bool(self.filing_form) and self.filing_form.upper().endswith(AMENDMENT_FORM_SUFFIX)

    def dedupe_key(self) -> str:
        """Identity key for 'have we already recorded this exact document'.

        Prefers the regulator-assigned document identity (accession number
        plus the specific document within it) since that is stable even if
        the document is later re-hosted at a different URL. Falls back to
        the URL only when no such identity exists (e.g. an IR press
        release with no accession number).
        """
        if self.accession_number:
            return f"{self.issuer_id}:{self.source}:{self.accession_number}:{self.document_id or self.url}"
        return f"{self.issuer_id}:{self.source}:{self.url}"


class EarningsEventStatus(str, enum.Enum):
    DETECTED = "DETECTED"
    SOURCES_PARTIAL = "SOURCES_PARTIAL"
    FLASH_READY = "FLASH_READY"
    FLASH_SENT = "FLASH_SENT"
    FILING_COMPLETE = "FILING_COMPLETE"
    TRANSCRIPT_PENDING = "TRANSCRIPT_PENDING"
    FULL_REPORT_READY = "FULL_REPORT_READY"
    FULL_REPORT_SENT = "FULL_REPORT_SENT"
    VALIDATION_WARNING = "VALIDATION_WARNING"
    VALIDATION_FAILED = "VALIDATION_FAILED"
    CORRECTED = "CORRECTED"
    CLOSED = "CLOSED"


class DeliveryStatus(str, enum.Enum):
    """Whether an event's AI summary has gone out in a digest yet -- kept
    entirely separate from `EarningsEventStatus` (which tracks document
    collection / report generation): this is the *delivery* state machine.

    NEW -> READY_FOR_DIGEST -> DELIVERED
                                   |
                                   v (material amendment arrives later)
                              CORRECTED -> DELIVERED (redelivered, next digest)

    An event only appears in a digest while its delivery_status is
    READY_FOR_DIGEST or CORRECTED; DELIVERED events are never picked up
    again, which is what makes exactly-once delivery hold.
    """

    NEW = "NEW"
    READY_FOR_DIGEST = "READY_FOR_DIGEST"
    DELIVERED = "DELIVERED"
    CORRECTED = "CORRECTED"


class EarningsEvent(BaseModel):
    """A single earnings event for a canonical issuer and fiscal period.

    Exactly one event exists per (issuer_id, period_end_date) regardless of
    how many aliased tickers, sources, or documents contributed to it. Two
    filings on the same calendar date are only merged into one event if
    they share the same period_end_date -- same-day filing is never used
    as a matching signal on its own.
    """

    issuer_id: str
    period_end_date: date
    fiscal_quarter: Optional[int] = None  # None for an annual (10-K/40-F/20-F/AIF) event
    fiscal_year: int
    fiscal_period_label: str

    filings: list[Filing] = Field(default_factory=list)
    status: EarningsEventStatus = EarningsEventStatus.DETECTED

    flash_report_markdown: Optional[str] = None
    flash_ready_at: Optional[datetime] = None
    full_report_markdown: Optional[str] = None
    full_report_ready_at: Optional[datetime] = None

    validation_issues: list["ReportValidationIssue"] = Field(default_factory=list)
    correction_notes: list[str] = Field(default_factory=list)

    # --- Delivery tracking: never emailed immediately. A digest is the only
    # thing that ever sends mail; these fields record whether/when/in-which
    # digest this event's AI summary actually went out.
    delivery_status: DeliveryStatus = DeliveryStatus.NEW
    digest_sent_at: Optional[datetime] = None
    digest_id: Optional[str] = None

    first_detected_at: Optional[datetime] = None
    last_updated_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None

    def event_key(self) -> str:
        return f"{self.issuer_id}:{self.period_end_date.isoformat()}"

    def has_filing_type(self, filing_type: FilingType) -> bool:
        return any(f.filing_type == filing_type for f in self.filings)

    def has_periodic_filing(self) -> bool:
        return any(f.filing_type in PERIODIC_FILING_TYPES for f in self.filings)

    def has_earnings_release(self) -> bool:
        return any(f.is_earnings_related for f in self.filings)

    def ai_summary_markdown(self) -> str:
        """The most complete AI-generated summary available for this event
        (the full report once one exists, otherwise the flash)."""
        return self.full_report_markdown or self.flash_report_markdown or ""


class ReportValidationIssue(BaseModel):
    claim: str
    reason: str
    severity: str  # "blocking" | "warning"


class ReportValidationResult(BaseModel):
    passed: bool
    issues: list[ReportValidationIssue] = Field(default_factory=list)
