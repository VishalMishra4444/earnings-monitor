"""Loads config/companies.yaml and config/unresolved_tickers.yaml into models.

This is the single source of truth for "which issuers do we monitor, and
what ticker(s) map to which canonical issuer." No other module should parse
these YAML files directly.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

import yaml

from src.models import Issuer, UnresolvedTicker


class UnknownTickerError(KeyError):
    pass


class IssuerRegistry:
    def __init__(self, issuers: list[Issuer], unresolved: list[UnresolvedTicker]) -> None:
        self._issuers_by_id: dict[str, Issuer] = {i.canonical_issuer_id: i for i in issuers}
        self._ticker_to_issuer_id: dict[str, str] = {}
        for issuer in issuers:
            for ticker in issuer.all_tickers():
                self._ticker_to_issuer_id[ticker.upper()] = issuer.canonical_issuer_id
        self._unresolved_by_ticker: dict[str, UnresolvedTicker] = {
            u.raw_ticker.upper(): u for u in unresolved
        }

    @classmethod
    def load(cls, config_dir: Path) -> "IssuerRegistry":
        companies_path = config_dir / "companies.yaml"
        unresolved_path = config_dir / "unresolved_tickers.yaml"

        companies_raw = yaml.safe_load(companies_path.read_text()) or {}
        unresolved_raw = yaml.safe_load(unresolved_path.read_text()) or {}

        issuers = [Issuer.model_validate(item) for item in companies_raw.get("issuers", [])]
        unresolved = [UnresolvedTicker.model_validate(item) for item in unresolved_raw.get("unresolved", [])]
        return cls(issuers, unresolved)

    def monitored_issuers(self) -> list[Issuer]:
        return [i for i in self._issuers_by_id.values() if i.monitoring_enabled]

    def all_issuers(self) -> list[Issuer]:
        return list(self._issuers_by_id.values())

    def get_issuer(self, canonical_issuer_id: str) -> Issuer:
        try:
            return self._issuers_by_id[canonical_issuer_id]
        except KeyError as exc:
            raise UnknownTickerError(canonical_issuer_id) from exc

    def resolve_ticker(self, ticker: str) -> Optional[Issuer]:
        """Resolve a raw ticker (primary or alias) to its canonical issuer.

        Returns None if the ticker is unresolved/excluded rather than raising,
        since callers typically want to skip unresolved tickers gracefully.
        """
        issuer_id = self._ticker_to_issuer_id.get(ticker.upper())
        if issuer_id is None:
            return None
        return self._issuers_by_id[issuer_id]

    def unresolved_reason(self, ticker: str) -> Optional[UnresolvedTicker]:
        return self._unresolved_by_ticker.get(ticker.upper())
