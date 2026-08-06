"""Application configuration and the monitored-company registry.

All secrets/credentials come only from environment variables (see
.env.example). config/companies.yaml is the single source of truth for
which companies are monitored and how to reach their official filings.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Identification (required by SEC EDGAR's fair-access policy)
    sec_user_agent: str = Field(default="earnings-monitor/1.0 (contact: unset@example.com)")

    # SMTP / email
    smtp_host: str = "localhost"
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_use_tls: bool = True
    email_from: str = "alerts@example.com"
    # Destination for every digest and test email. Comma-separated if more
    # than one address is ever needed.
    digest_recipient: str = ""

    # LLM (AI summaries)
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-sonnet-5"

    # Networking / throttling
    http_timeout_seconds: float = 30.0
    http_max_retries: int = 5
    sec_requests_per_second: float = 4.0
    foreign_requests_per_second: float = 1.0

    # Storage
    database_path: Path = Path("data/state.db")
    source_cache_dir: Path = Path("data/source_cache")
    log_dir: Path = Path("output/logs")
    config_dir: Path = Path("config")

    # Runtime
    log_level: str = "INFO"
    dry_run: bool = False

    @property
    def digest_recipients(self) -> list[str]:
        return [addr.strip() for addr in self.digest_recipient.split(",") if addr.strip()]

    def ensure_directories(self) -> None:
        for path in (self.database_path.parent, self.source_cache_dir, self.log_dir):
            path.mkdir(parents=True, exist_ok=True)


def get_settings() -> Settings:
    """Return a freshly-loaded Settings instance (not cached: cheap to build,
    and tests/CLI invocations may set env vars at different points)."""
    return Settings()


@dataclass
class Company:
    """A verified, monitorable company, keyed by a stable ticker."""

    ticker: str
    legal_name: str
    aliases: list[str] = field(default_factory=list)
    exchange: str = ""
    country: str = ""
    sec_cik: Optional[str] = None
    ir_url: Optional[str] = None
    filings_url: Optional[str] = None
    issuer_type: str = "domestic"  # domestic | foreign_private_issuer | foreign_non_sec
    fiscal_year_end_month: int = 12
    monitoring_enabled: bool = True

    def all_tickers(self) -> list[str]:
        return [self.ticker, *self.aliases]


def _load_company(raw: dict) -> Company:
    sec_cik = raw.get("sec_cik")
    if sec_cik:
        sec_cik = str(sec_cik).strip().zfill(10)
    return Company(
        ticker=raw["primary_ticker"],
        legal_name=raw["legal_name"],
        aliases=list(raw.get("aliases") or []),
        exchange=raw.get("exchange", ""),
        country=raw.get("country_of_incorporation", ""),
        sec_cik=sec_cik,
        ir_url=raw.get("ir_url"),
        filings_url=raw.get("filings_url"),
        issuer_type=raw.get("issuer_type", "domestic"),
        fiscal_year_end_month=int(raw.get("fiscal_year_end_month", 12)),
        monitoring_enabled=bool(raw.get("monitoring_enabled", True)),
    )


class CompanyRegistry:
    """Loads config/companies.yaml; resolves a ticker (primary or alias) to
    its canonical Company."""

    def __init__(self, companies: list[Company]) -> None:
        self._by_ticker: dict[str, Company] = {c.ticker: c for c in companies}
        self._alias_to_ticker: dict[str, str] = {}
        for company in companies:
            for ticker in company.all_tickers():
                self._alias_to_ticker[ticker.upper()] = company.ticker

    @classmethod
    def load(cls, config_dir: Path) -> "CompanyRegistry":
        companies_path = config_dir / "companies.yaml"
        raw = yaml.safe_load(companies_path.read_text()) or {}
        companies = [_load_company(item) for item in raw.get("issuers", [])]
        return cls(companies)

    def monitored(self) -> list[Company]:
        return [c for c in self._by_ticker.values() if c.monitoring_enabled]

    def all(self) -> list[Company]:
        return list(self._by_ticker.values())

    def resolve(self, ticker: str) -> Optional[Company]:
        canonical = self._alias_to_ticker.get(ticker.upper())
        if canonical is None:
            return None
        return self._by_ticker.get(canonical)
