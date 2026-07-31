import smtplib
from datetime import date

import pytest

from src.models import ActiveStatus, EarningsEvent, Issuer, IssuerType, SecurityType
from src.notification_service import NotificationService


class FakeSmtp:
    instances: list["FakeSmtp"] = []

    def __init__(self, host, port, timeout=None):
        self.host = host
        self.port = port
        self.sent: list[tuple[str, list[str], str]] = []
        self.started_tls = False
        self.login_called_with = None
        FakeSmtp.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self):
        self.started_tls = True

    def login(self, username, password):
        self.login_called_with = (username, password)

    def sendmail(self, from_addr, to_addrs, message):
        self.sent.append((from_addr, to_addrs, message))


@pytest.fixture(autouse=True)
def reset_fake_smtp_instances():
    FakeSmtp.instances.clear()
    yield
    FakeSmtp.instances.clear()


def make_issuer() -> Issuer:
    return Issuer(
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


def make_event() -> EarningsEvent:
    return EarningsEvent(
        issuer_id="ACME",
        period_end_date=date(2026, 3, 31),
        fiscal_year=2026,
        fiscal_quarter=1,
        fiscal_period_label="Q1 FY2026",
        flash_report_markdown="# Flash body",
        full_report_markdown="# Full report body",
    )


def make_service(**overrides) -> NotificationService:
    defaults = dict(
        smtp_host="smtp.example.com", smtp_port=587, smtp_username="", smtp_password="",
        smtp_use_tls=True, email_from="alerts@example.com",
    )
    defaults.update(overrides)
    return NotificationService(**defaults)


def test_send_flash_skips_when_no_recipients(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    make_service().send_flash(make_issuer(), make_event(), recipients=[])
    assert FakeSmtp.instances == []


def test_send_flash_dry_run_does_not_connect(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    make_service(dry_run=True).send_flash(make_issuer(), make_event(), recipients=["research@example.com"])
    assert FakeSmtp.instances == []


def test_send_flash_sends_via_smtp_with_tls_and_login(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    service = make_service(smtp_username="user", smtp_password="pass")

    service.send_flash(make_issuer(), make_event(), recipients=["research@example.com"])

    assert len(FakeSmtp.instances) == 1
    smtp = FakeSmtp.instances[0]
    assert smtp.started_tls is True
    assert smtp.login_called_with == ("user", "pass")
    assert len(smtp.sent) == 1
    from_addr, to_addrs, message = smtp.sent[0]
    assert from_addr == "alerts@example.com"
    assert to_addrs == ["research@example.com"]
    assert "Flash body" in message


def test_send_full_report_uses_full_report_markdown(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    make_service().send_full_report(make_issuer(), make_event(), recipients=["research@example.com"])

    assert len(FakeSmtp.instances) == 1
    _, _, message = FakeSmtp.instances[0].sent[0]
    assert "Full report body" in message
    assert "Flash body" not in message


def test_send_correction_includes_summary_and_correction_tag(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    make_service().send_correction(
        make_issuer(), make_event(), recipients=["research@example.com"],
        correction_summary="Revenue was restated from $10M to $11M.",
    )

    assert len(FakeSmtp.instances) == 1
    subject_line = [line for line in FakeSmtp.instances[0].sent[0][2].splitlines() if line.startswith("Subject:")][0]
    assert "CORRECTION" in subject_line
    assert "Revenue was restated" in FakeSmtp.instances[0].sent[0][2]


def test_send_test_email_delivers_to_recipients(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    make_service().send_test_email(["research@example.com"])

    assert len(FakeSmtp.instances) == 1
    assert FakeSmtp.instances[0].sent[0][1] == ["research@example.com"]
