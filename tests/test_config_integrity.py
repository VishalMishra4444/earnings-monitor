"""Deterministic checks on the actual Phase 1 validation output committed
to config/. These guard against regressions to the special-case handling
called out in the validation requirements (duplicate listings, BRK.B
formatting, NYRT.ESC classification, etc.) surviving a future re-run of the
research/merge pipeline.
"""
from pathlib import Path

from src.issuer_registry import IssuerRegistry

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"


def load_registry() -> IssuerRegistry:
    return IssuerRegistry.load(CONFIG_DIR)


def test_drt_and_drttf_resolve_to_the_same_canonical_issuer():
    registry = load_registry()
    drt = registry.resolve_ticker("DRT")
    drttf = registry.resolve_ticker("DRTTF")
    assert drt is not None
    assert drttf is not None
    assert drt.canonical_issuer_id == drttf.canonical_issuer_id


def test_jet_and_jetmf_resolve_to_the_same_canonical_issuer():
    registry = load_registry()
    jet = registry.resolve_ticker("JET")
    jetmf = registry.resolve_ticker("JETMF")
    assert jet is not None
    assert jetmf is not None
    assert jet.canonical_issuer_id == jetmf.canonical_issuer_id


def test_brkb_resolves_with_dash_normalized_ticker():
    registry = load_registry()
    issuer = registry.resolve_ticker("BRK.B") or registry.resolve_ticker("BRK-B")
    assert issuer is not None
    assert "Berkshire" in issuer.legal_name


def test_bam_and_bn_are_distinct_issuers():
    registry = load_registry()
    bam = registry.resolve_ticker("BAM")
    bn = registry.resolve_ticker("BN")
    assert bam is not None
    assert bn is not None
    assert bam.canonical_issuer_id != bn.canonical_issuer_id


def test_csu_is_verified_foreign_with_no_sec_cik():
    registry = load_registry()
    csu = registry.resolve_ticker("CSU")
    assert csu is not None
    assert csu.sec_cik is None


def test_nyrt_esc_is_excluded_from_monitored_issuers():
    registry = load_registry()
    assert registry.resolve_ticker("NYRT.ESC") is None
    unresolved = registry.unresolved_reason("NYRT.ESC")
    assert unresolved is not None
    assert unresolved.monitoring_enabled is False


def test_every_monitored_issuer_has_evidence_urls():
    registry = load_registry()
    for issuer in registry.monitored_issuers():
        assert issuer.evidence_urls, f"{issuer.canonical_issuer_id} has no evidence_urls"


def test_no_duplicate_canonical_issuer_ids():
    registry = load_registry()
    ids = [i.canonical_issuer_id for i in registry.all_issuers()]
    assert len(ids) == len(set(ids))
