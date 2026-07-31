"""Sends generated reports by email via SMTP.

Credentials come only from environment variables (see `configuration.py`);
nothing here ever hard-codes a secret. Sends retry with exponential backoff
on transient SMTP failures.
"""
from __future__ import annotations

import logging
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from src.models import EarningsEvent, Issuer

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
    ) -> None:
        self._smtp_host = smtp_host
        self._smtp_port = smtp_port
        self._smtp_username = smtp_username
        self._smtp_password = smtp_password
        self._smtp_use_tls = smtp_use_tls
        self._email_from = email_from
        self._max_retries = max_retries
        self._dry_run = dry_run

    def send_report(self, issuer: Issuer, event: EarningsEvent, recipients: list[str]) -> None:
        if not recipients:
            logger.warning("no recipients configured; skipping send for %s", issuer.canonical_issuer_id)
            return

        subject = f"[Earnings Monitor] {issuer.legal_name} ({issuer.primary_ticker}) — {event.fiscal_period_label}"
        message = MIMEMultipart("alternative")
        message["Subject"] = subject
        message["From"] = self._email_from
        message["To"] = ", ".join(recipients)
        message.attach(MIMEText(event.report_markdown or "", "plain"))

        if self._dry_run:
            logger.info("DRY_RUN enabled; not sending email for %s: %s", issuer.canonical_issuer_id, subject)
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
