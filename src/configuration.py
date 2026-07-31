"""Application configuration, sourced only from environment variables / .env.

No secrets are ever hard-coded or committed; see .env.example for the full
list of supported variables.
"""
from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Identification
    sec_user_agent: str = Field(
        default="earnings-monitor/1.0 (contact: unset@example.com)",
        description="Required by SEC EDGAR's fair-access policy on every request.",
    )

    # SMTP / email
    smtp_host: str = "localhost"
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_use_tls: bool = True
    email_from: str = "alerts@example.com"
    email_to: str = ""

    # LLM
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-sonnet-5"

    # Networking / throttling
    http_timeout_seconds: float = 30.0
    http_max_retries: int = 5
    sec_requests_per_second: float = 4.0
    ir_requests_per_second: float = 1.0

    # Storage
    database_path: Path = Path("data/state.db")
    source_cache_dir: Path = Path("data/source_cache")
    output_reports_dir: Path = Path("output/reports")
    log_dir: Path = Path("output/logs")

    config_dir: Path = Path("config")
    prompts_dir: Path = Path("prompts")

    # Runtime
    log_level: str = "INFO"
    dry_run: bool = False

    @property
    def email_recipients(self) -> list[str]:
        return [addr.strip() for addr in self.email_to.split(",") if addr.strip()]

    def ensure_directories(self) -> None:
        for path in (
            self.database_path.parent,
            self.source_cache_dir,
            self.output_reports_dir,
            self.log_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)


def get_settings() -> Settings:
    """Return a freshly-loaded Settings instance.

    Not cached: tests and CLI invocations may set environment variables at
    different points in their lifecycle, and Settings() is cheap to build.
    """
    return Settings()
