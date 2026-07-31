from pathlib import Path

import yaml

from src.issuer_registry import IssuerRegistry

COMPANIES_YAML = {
    "issuers": [
        {
            "canonical_issuer_id": "DRT",
            "legal_name": "DIRTT Environmental Solutions Ltd.",
            "primary_ticker": "DRT",
            "aliases": ["DRTTF"],
            "exchange": "Toronto Stock Exchange (TSX)",
            "country_of_incorporation": "Canada (Alberta)",
            "reporting_jurisdiction": "Canada / SEDAR+ + US / SEC",
            "sec_cik": "1340476",
            "issuer_type": "domestic",
            "active_status": "active",
            "security_type": "common_stock",
            "monitoring_enabled": True,
        },
        {
            "canonical_issuer_id": "AIRT",
            "legal_name": "Air T, Inc.",
            "primary_ticker": "AIRT",
            "exchange": "Nasdaq",
            "country_of_incorporation": "United States (Delaware)",
            "reporting_jurisdiction": "US / SEC",
            "sec_cik": "353184",
            "issuer_type": "domestic",
            "active_status": "active",
            "security_type": "common_stock",
            "monitoring_enabled": True,
        },
    ]
}

UNRESOLVED_YAML = {
    "unresolved": [
        {
            "raw_ticker": "BSGF",
            "normalized_ticker": "BSGF",
            "status": "NOT_FOUND",
            "reason": "No matching issuer found.",
            "monitoring_enabled": False,
        }
    ]
}


def _write_config(tmp_path: Path) -> Path:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "companies.yaml").write_text(yaml.safe_dump(COMPANIES_YAML))
    (config_dir / "unresolved_tickers.yaml").write_text(yaml.safe_dump(UNRESOLVED_YAML))
    return config_dir


def test_resolve_ticker_by_primary_ticker(tmp_path: Path):
    registry = IssuerRegistry.load(_write_config(tmp_path))
    issuer = registry.resolve_ticker("AIRT")
    assert issuer is not None
    assert issuer.canonical_issuer_id == "AIRT"


def test_resolve_ticker_by_alias_maps_to_canonical_issuer(tmp_path: Path):
    registry = IssuerRegistry.load(_write_config(tmp_path))
    issuer = registry.resolve_ticker("DRTTF")
    assert issuer is not None
    assert issuer.canonical_issuer_id == "DRT"
    assert issuer.primary_ticker == "DRT"


def test_resolve_ticker_is_case_insensitive(tmp_path: Path):
    registry = IssuerRegistry.load(_write_config(tmp_path))
    assert registry.resolve_ticker("airt") is not None


def test_resolve_ticker_returns_none_for_unresolved(tmp_path: Path):
    registry = IssuerRegistry.load(_write_config(tmp_path))
    assert registry.resolve_ticker("BSGF") is None


def test_unresolved_reason_returns_record(tmp_path: Path):
    registry = IssuerRegistry.load(_write_config(tmp_path))
    unresolved = registry.unresolved_reason("BSGF")
    assert unresolved is not None
    assert unresolved.status == "NOT_FOUND"


def test_monitored_issuers_only_returns_enabled_issuers(tmp_path: Path):
    registry = IssuerRegistry.load(_write_config(tmp_path))
    monitored_ids = {i.canonical_issuer_id for i in registry.monitored_issuers()}
    assert monitored_ids == {"DRT", "AIRT"}
