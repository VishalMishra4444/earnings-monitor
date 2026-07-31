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

    @field_validator("sec_cik")
    @classmethod
    def _pad_cik(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        digits = value.strip().lstrip("CIK").lstrip("cik").strip()
        if not digits:
            return None
        return digits.zfill(10)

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
    TRANSCRIPT = "TRANSCRIPT"
    OTHER = "OTHER"


class Filing(BaseModel):
    """A single filing or press release discovered for an issuer."""

    issuer_id: str
    source: str  # "sec", "sedar_plus", "ir_page", "other_regulator"
    filing_type: FilingType
    title: str
    url: str
    filed_at: datetime
    accession_number: Optional[str] = None
    fiscal_period_end: Optional[date] = None
    fiscal_period_label: Optional[str] = None
    content_hash: Optional[str] = None
    raw_text_path: Optional[str] = None

    def dedupe_key(self) -> str:
        return f"{self.issuer_id}:{self.source}:{self.accession_number or self.url}"


class EarningsEventStatus(str, enum.Enum):
    PENDING = "pending"
    FILING_DETECTED = "filing_detected"
    REPORT_DRAFTED = "report_drafted"
    REPORT_VALIDATED = "report_validated"
    REPORT_SENT = "report_sent"
    FAILED = "failed"


class EarningsEvent(BaseModel):
    """A single earnings event for a canonical issuer and fiscal period.

    Exactly one event exists per (issuer_id, fiscal_period_label) regardless
    of how many aliased tickers or sources contributed filings to it.
    """

    issuer_id: str
    fiscal_period_label: str
    fiscal_period_end: Optional[date] = None
    filings: list[Filing] = Field(default_factory=list)
    status: EarningsEventStatus = EarningsEventStatus.PENDING
    report_markdown: Optional[str] = None
    report_kind: Optional[str] = None  # "filing_alert" | "earnings_flash" | "full_earnings_report"

    def event_key(self) -> str:
        return f"{self.issuer_id}:{self.fiscal_period_label}"


class ReportValidationIssue(BaseModel):
    claim: str
    reason: str
    severity: str  # "blocking" | "warning"


class ReportValidationResult(BaseModel):
    passed: bool
    issues: list[ReportValidationIssue] = Field(default_factory=list)
