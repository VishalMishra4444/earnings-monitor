"""Sends email over SMTP, with retry/backoff on transient failures.

This module has exactly one responsibility: given a fully-composed subject
and body (plain text, optionally with an HTML alternative), send it. It has
no knowledge of events, digests, or the database -- `digest_builder` renders
digest content from persisted events, and `main.maybe_send_digest` decides
when to call `send_digest_email`/marks events delivered only after this
module confirms the send actually succeeded. Nothing is ever queued here:
there is no "compose now, send later" path, which is what guarantees a
report is never emailed before its digest slot and never emailed twice.

Credentials come only from environment variables (see `configuration.py`);
nothing here ever hard-codes a secret.
"""
from __future__ import annotations

import logging
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Optional

from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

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

    def send_digest_email(
        self, subject: str, text_body: str, html_body: str, recipients: list[str]
    ) -> None:
        """Send the twice-daily digest. Raises on failure (after retries are
        exhausted) rather than swallowing the error, so callers can tell a
        real send apart from a dry run/no-recipients no-op and only mark
        events delivered once mail has actually gone out."""
        self._send(subject, text_body, recipients, html_body=html_body)

    def send_test_email(self, recipients: list[str]) -> None:
        self._send(
            "[Earnings Monitor] Test email",
            "This is a test email from earnings-monitor confirming SMTP delivery is working.",
            recipients,
        )

    def _send(self, subject: str, text_body: str, recipients: list[str], html_body: Optional[str] = None) -> None:
        if not recipients:
            logger.warning("no recipients configured; skipping send: %s", subject)
            return

        message = MIMEMultipart("alternative")
        message["Subject"] = subject
        message["From"] = self._email_from
        message["To"] = ", ".join(recipients)
        message.attach(MIMEText(text_body, "plain"))
        if html_body:
            message.attach(MIMEText(html_body, "html"))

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
