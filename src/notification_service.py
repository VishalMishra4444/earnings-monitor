"""Composes notifications and sends them by email via SMTP.

Credentials come only from environment variables (see `configuration.py`);
nothing here ever hard-codes a secret. Sends retry with exponential backoff
on transient SMTP failures.

Individual events (flash/full report/correction) are never emailed
immediately: `send_flash`/`send_full_report`/`send_correction` compose the
usual subject/body and queue them (via `StateStore.queue_notification`) for
the next digest. `send_digest` is the only path that actually calls SMTP for
these, draining whatever queued since the last digest into a single email --
or a "No New Updates" email if nothing queued. `send_test_email` is the one
exception: it sends immediately, since its purpose is to confirm SMTP
delivery itself works, independent of the digest.
"""
from __future__ import annotations

import logging
import smtplib
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Optional

from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from src.models import EarningsEvent, Issuer
from src.scheduler import EASTERN
from src.state_manager import StateStore

logger = logging.getLogger(__name__)

_RETRYABLE_SMTP_ERRORS = (smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected, TimeoutError, OSError)


class NotificationService:
    def __init__(
        self,
        smtp_host: str,
        smtp_port: int,
        smtp_username: str,
        smtp_password: str,
        smtp_use_tls: bool,
        email_from: str,
        max_retries: int = 5,
        dry_run: bool = False,
        store: Optional[StateStore] = None,
    ) -> None:
        self._smtp_host = smtp_host
        self._smtp_port = smtp_port
        self._smtp_username = smtp_username
        self._smtp_password = smtp_password
        self._smtp_use_tls = smtp_use_tls
        self._email_from = email_from
        self._max_retries = max_retries
        self._dry_run = dry_run
        self._store = store

    def send_flash(self, issuer: Issuer, event: EarningsEvent, recipients: list[str]) -> None:
        subject = f"[Earnings Flash] {issuer.legal_name} ({issuer.primary_ticker}) — {event.fiscal_period_label}"
        self._queue(subject, event.flash_report_markdown or "")

    def send_full_report(self, issuer: Issuer, event: EarningsEvent, recipients: list[str]) -> None:
        subject = f"[Earnings Report] {issuer.legal_name} ({issuer.primary_ticker}) — {event.fiscal_period_label}"
        self._queue(subject, event.full_report_markdown or "")

    def send_correction(
        self, issuer: Issuer, event: EarningsEvent, recipients: list[str], correction_summary: str
    ) -> None:
        subject = (
            f"[CORRECTION] {issuer.legal_name} ({issuer.primary_ticker}) — {event.fiscal_period_label}"
        )
        body = (
            f"An amended filing materially changed a previously reported figure or disclosure "
            f"for {issuer.legal_name} ({event.fiscal_period_label}).\n\n{correction_summary}"
        )
        self._queue(subject, body)

    def send_test_email(self, recipients: list[str]) -> None:
        self._send_markdown(
            "[Earnings Monitor] Test email",
            "This is a test email from earnings-monitor confirming SMTP delivery is working.",
            recipients,
        )

    def send_digest(self, recipients: list[str], now: Optional[datetime] = None) -> None:
        """Send the twice-daily digest: everything queued since the last
        one, or a "No New Updates" email if nothing queued. The queue is
        only drained on an actual (non-dry-run) send, so a dry run never
        loses queued notifications."""
        now = now or datetime.now(timezone.utc)
        window_label = now.astimezone(EASTERN).strftime("%b %d, %Y %I:%M %p ET")

        if self._dry_run:
            logger.info("DRY_RUN enabled; not sending digest (%s)", window_label)
            return

        if self._store is None:
            raise RuntimeError("NotificationService requires a store to send a digest")

        items = self._store.pop_pending_notifications()
        if not items:
            subject = f"[Earnings Monitor] Daily Digest — No New Updates ({window_label})"
            body = "No new earnings-related updates in the past reporting period."
        else:
            subject = f"[Earnings Monitor] Daily Digest — {len(items)} update(s) ({window_label})"
            sections = [f"{item.subject}\n{'-' * len(item.subject)}\n{item.body}" for item in items]
            body = "\n\n\n".join(sections)

        self._send_markdown(subject, body, recipients)

    def _queue(self, subject: str, body: str) -> None:
        if self._dry_run:
            logger.info("DRY_RUN enabled; not queuing notification: %s", subject)
            return
        if self._store is None:
            raise RuntimeError("NotificationService requires a store to queue notifications for the digest")
        self._store.queue_notification(subject, body)
        logger.info("queued for next digest: %s", subject)

    def _send_markdown(self, subject: str, body: str, recipients: list[str]) -> None:
        if not recipients:
            logger.warning("no recipients configured; skipping send: %s", subject)
            return

        message = MIMEMultipart("alternative")
        message["Subject"] = subject
        message["From"] = self._email_from
        message["To"] = ", ".join(recipients)
        message.attach(MIMEText(body, "plain"))

        if self._dry_run:
            logger.info("DRY_RUN enabled; not sending email: %s", subject)
            return

        self._send_with_retry(message, recipients)

    def _send_with_retry(self, message: MIMEMultipart, recipients: list[str]) -> None:
        @retry(
            stop=stop_after_attempt(self._max_retries),
            wait=wait_exponential(multiplier=1, min=2, max=60),
            retry=retry_if_exception_type(_RETRYABLE_SMTP_ERRORS),
            reraise=True,
        )
        def _do_send() -> None:
            with smtplib.SMTP(self._smtp_host, self._smtp_port, timeout=30) as smtp:
                if self._smtp_use_tls:
                    smtp.starttls()
                if self._smtp_username:
                    smtp.login(self._smtp_username, self._smtp_password)
                smtp.sendmail(self._email_from, recipients, message.as_string())

        _do_send()
