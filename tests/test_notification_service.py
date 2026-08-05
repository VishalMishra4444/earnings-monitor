import smtplib

import pytest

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


def make_service(**overrides) -> NotificationService:
    defaults = dict(
        smtp_host="smtp.example.com", smtp_port=587, smtp_username="", smtp_password="",
        smtp_use_tls=True, email_from="alerts@example.com",
    )
    defaults.update(overrides)
    return NotificationService(**defaults)


# --- send_digest_email ----------------------------------------------------


def test_send_digest_email_skips_when_no_recipients(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    make_service().send_digest_email("Subject", "text body", "<p>html body</p>", recipients=[])
    assert FakeSmtp.instances == []


def test_send_digest_email_dry_run_does_not_connect(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    make_service(dry_run=True).send_digest_email(
        "Subject", "text body", "<p>html body</p>", recipients=["research@example.com"]
    )
    assert FakeSmtp.instances == []


def test_send_digest_email_sends_both_text_and_html_parts(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    service = make_service(smtp_username="user", smtp_password="pass")

    service.send_digest_email(
        "Earnings Monitor Digest – August 05, 2026",
        "plain text digest body",
        "<h1>html digest body</h1>",
        recipients=["research@example.com"],
    )

    assert len(FakeSmtp.instances) == 1
    smtp = FakeSmtp.instances[0]
    assert smtp.started_tls is True
    assert smtp.login_called_with == ("user", "pass")
    assert len(smtp.sent) == 1
    from_addr, to_addrs, message = smtp.sent[0]
    assert from_addr == "alerts@example.com"
    assert to_addrs == ["research@example.com"]
    assert "plain text digest body" in message
    assert "html digest body" in message


def test_send_digest_email_raises_after_retries_exhausted(monkeypatch):
    class AlwaysFailingSmtp(FakeSmtp):
        def __enter__(self):
            raise smtplib.SMTPConnectError(421, "connection refused")

    monkeypatch.setattr(smtplib, "SMTP", AlwaysFailingSmtp)
    service = make_service(max_retries=2)

    with pytest.raises(smtplib.SMTPConnectError):
        service.send_digest_email("Subject", "text", "<p>html</p>", recipients=["research@example.com"])


# --- send_test_email -------------------------------------------------------


def test_send_test_email_delivers_to_recipients(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    make_service().send_test_email(["research@example.com"])

    assert len(FakeSmtp.instances) == 1
    assert FakeSmtp.instances[0].sent[0][1] == ["research@example.com"]
