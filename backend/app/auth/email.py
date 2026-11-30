"""Email delivery adapter for verification and password-reset links.

No provider is configured by default. In that case `send()` returns False and the API says
explicitly that no email was sent; it never pretends an external service succeeded. The
token itself is only returned to the API response in development, for local testing.
"""
import logging
import smtplib
from email.message import EmailMessage
from urllib.parse import urlencode

import httpx

from app.config import Settings

logger = logging.getLogger("documind")


def _link(base_url: str, token: str) -> str:
    separator = "&" if "?" in base_url else "?"
    return f"{base_url}{separator}{urlencode({'token': token})}"


class EmailSender:
    def send_verification(self, email: str, token: str, settings: Settings) -> bool:
        raise NotImplementedError

    def send_password_reset(self, email: str, token: str, settings: Settings) -> bool:
        raise NotImplementedError


class NoopEmailSender(EmailSender):
    """The honest local fallback: no provider, no delivery, no false success."""

    def send_verification(self, email: str, token: str, settings: Settings) -> bool:
        return False

    def send_password_reset(self, email: str, token: str, settings: Settings) -> bool:
        return False


class SmtpEmailSender(EmailSender):
    """Standard SMTP/STARTTLS delivery using only the Python standard library."""

    def send_verification(self, email: str, token: str, settings: Settings) -> bool:
        link = _link(settings.email_verification_base_url, token)
        return self._send(
            settings,
            email,
            "Verify your DocuMind email",
            f"Open this link to verify your email address:\n\n{link}\n\n"
            "The link expires soon and can only be used once.\n",
        )

    def send_password_reset(self, email: str, token: str, settings: Settings) -> bool:
        link = _link(settings.password_reset_base_url, token)
        return self._send(
            settings,
            email,
            "Reset your DocuMind password",
            f"Open this link to choose a new password:\n\n{link}\n\n"
            "The link expires soon and can only be used once. If you did not ask for this, ignore it.\n",
        )

    @staticmethod
    def _send(settings: Settings, to: str, subject: str, body: str) -> bool:
        message = EmailMessage()
        message["From"] = settings.smtp_from or settings.email_from
        message["To"] = to
        message["Subject"] = subject
        message.set_content(body)
        try:
            with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10) as client:
                if settings.smtp_use_tls:
                    client.starttls()
                if settings.smtp_username:
                    client.login(settings.smtp_username, settings.smtp_password)
                client.send_message(message)
            return True
        except (OSError, smtplib.SMTPException):
            logger.warning("SMTP delivery failed (provider name and recipient withheld).")
            return False


class ResendEmailSender(EmailSender):
    """Resend HTTP API using the already-installed httpx package."""

    def send_verification(self, email: str, token: str, settings: Settings) -> bool:
        link = _link(settings.email_verification_base_url, token)
        return self._post(
            settings,
            email,
            "Verify your DocuMind email",
            f"Open this link to verify your email address:\n\n{link}\n\n"
            "The link expires soon and can only be used once.\n",
        )

    def send_password_reset(self, email: str, token: str, settings: Settings) -> bool:
        link = _link(settings.password_reset_base_url, token)
        return self._post(
            settings,
            email,
            "Reset your DocuMind password",
            f"Open this link to choose a new password:\n\n{link}\n\n"
            "The link expires soon and can only be used once. If you did not ask for this, ignore it.\n",
        )

    @staticmethod
    def _post(settings: Settings, to: str, subject: str, body: str) -> bool:
        try:
            response = httpx.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {settings.resend_api_key}"},
                json={"from": settings.email_from, "to": [to], "subject": subject, "text": body},
                timeout=10.0,
            )
            if response.status_code >= 400:
                # Deliberately do not log the provider's body: it can echo addresses/keys.
                logger.warning("Email provider rejected a message (status %s).", response.status_code)
                return False
            return True
        except httpx.HTTPError:
            logger.warning("Email provider request failed (details withheld).")
            return False


def build_email_sender(settings: Settings) -> EmailSender:
    if settings.email_provider == "smtp" and settings.smtp_host:
        return SmtpEmailSender()
    if settings.email_provider == "resend" and settings.resend_api_key and settings.email_from:
        return ResendEmailSender()
    return NoopEmailSender()


def delivery_blocker(settings: Settings, *, sent: bool) -> str | None:
    """Return a machine code explaining why no email reached the recipient."""
    if isinstance(build_email_sender(settings), NoopEmailSender):
        return "EMAIL_PROVIDER_NOT_CONFIGURED"
    if not sent:
        # A provider is configured but the send failed. Never turn that into "sent".
        return "EMAIL_DELIVERY_FAILED"
    return None
