import smtplib
from datetime import date, datetime, timezone

import pytest

from src.models import ActiveStatus, EarningsEvent, Issuer, IssuerType, QueuedNotification, SecurityType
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


class FakeQueueStore:
    """Minimal stand-in for the two StateStore methods NotificationService
    actually needs, so these tests don't have to spin up SQLite."""

    def __init__(self) -> None:
        self.queued: list[tuple[str, str]] = []
        self._next_id = 1

    def queue_notification(self, subject: str, body: str) -> None:
        self.queued.append((subject, body))

    def pop_pending_notifications(self) -> list[QueuedNotification]:
        items = [
            QueuedNotification(id=self._next_id + i, subject=s, body=b, created_at=datetime.now(timezone.utc))
            for i, (s, b) in enumerate(self.queued)
        ]
        self._next_id += len(self.queued)
        self.queued.clear()
        return items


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


def make_service(store: FakeQueueStore | None = None, **overrides) -> NotificationService:
    defaults = dict(
        smtp_host="smtp.example.com", smtp_port=587, smtp_username="", smtp_password="",
        smtp_use_tls=True, email_from="alerts@example.com",
    )
    defaults.update(overrides)
    return NotificationService(store=store if store is not None else FakeQueueStore(), **defaults)


# --- Individual events queue instead of sending immediately ----------------


def test_send_flash_queues_instead_of_sending(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    store = FakeQueueStore()
    make_service(store=store).send_flash(make_issuer(), make_event(), recipients=["research@example.com"])

    assert FakeSmtp.instances == []  # nothing sent immediately
    assert len(store.queued) == 1
    subject, body = store.queued[0]
    assert "Acme, Inc." in subject
    assert "Flash body" in body


def test_send_full_report_queues_full_report_markdown(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    store = FakeQueueStore()
    make_service(store=store).send_full_report(make_issuer(), make_event(), recipients=["research@example.com"])

    assert FakeSmtp.instances == []
    assert len(store.queued) == 1
    _, body = store.queued[0]
    assert "Full report body" in body
    assert "Flash body" not in body


def test_send_correction_queues_with_summary_and_correction_tag(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    store = FakeQueueStore()
    make_service(store=store).send_correction(
        make_issuer(), make_event(), recipients=["research@example.com"],
        correction_summary="Revenue was restated from $10M to $11M.",
    )

    assert FakeSmtp.instances == []
    assert len(store.queued) == 1
    subject, body = store.queued[0]
    assert "CORRECTION" in subject
    assert "Revenue was restated" in body


def test_send_flash_dry_run_does_not_queue(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    store = FakeQueueStore()
    make_service(store=store, dry_run=True).send_flash(make_issuer(), make_event(), recipients=["research@example.com"])

    assert FakeSmtp.instances == []
    assert store.queued == []


# --- send_test_email still sends immediately (it tests SMTP itself) --------


def test_send_test_email_delivers_to_recipients(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    make_service().send_test_email(["research@example.com"])

    assert len(FakeSmtp.instances) == 1
    assert FakeSmtp.instances[0].sent[0][1] == ["research@example.com"]


# --- send_digest --------------------------------------------------------


def test_send_digest_sends_no_new_updates_when_queue_empty(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    store = FakeQueueStore()
    service = make_service(store=store)

    service.send_digest(["research@example.com"], now=datetime(2026, 8, 5, 10, 0, tzinfo=timezone.utc))

    assert len(FakeSmtp.instances) == 1
    _, to_addrs, message = FakeSmtp.instances[0].sent[0]
    assert to_addrs == ["research@example.com"]
    assert "No New Updates" in message


def test_send_digest_includes_all_queued_items_and_drains_queue(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    store = FakeQueueStore()
    service = make_service(store=store)
    service.send_flash(make_issuer(), make_event(), recipients=["research@example.com"])
    service.send_correction(
        make_issuer(), make_event(), recipients=["research@example.com"],
        correction_summary="Revenue restated from $10M to $11M.",
    )

    service.send_digest(["research@example.com"])

    assert len(FakeSmtp.instances) == 1
    _, _, message = FakeSmtp.instances[0].sent[0]
    assert "Flash body" in message
    assert "Revenue restated" in message
    assert store.queued == []  # drained


def test_send_digest_skips_smtp_when_no_recipients(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    store = FakeQueueStore()
    make_service(store=store).send_digest([])

    assert FakeSmtp.instances == []


def test_send_digest_dry_run_does_not_send_or_drain_queue(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    store = FakeQueueStore()
    store.queue_notification("Some subject", "Some body")
    service = make_service(store=store, dry_run=True)

    service.send_digest(["research@example.com"])

    assert FakeSmtp.instances == []
    assert len(store.queued) == 1  # preserved for a real send later
