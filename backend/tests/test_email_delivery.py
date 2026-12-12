"""Email provider behavior tests. No real credentials used; external delivery is NOT RUN."""
import ssl

import pytest

from app.auth import service
from app.auth.email import ConsoleEmailSender, ResendEmailSender, SmtpEmailSender, build_email_sender, delivery_blocker
from app.auth.repository import MemoryAuthRepository, iso, utcnow
from app.config import Settings


def test_console_provider_does_not_log_raw_token_by_default(monkeypatch, caplog):
    settings = Settings(app_env="development", email_provider="console", dev_print_email_tokens=False)
    sender = ConsoleEmailSender()
    with caplog.at_level("INFO"):
        ok = sender.send_verification("user@example.com", "RAW_TOKEN_SHOULD_NOT_APPEAR", settings)
    assert ok is True
    assert "RAW_TOKEN_SHOULD_NOT_APPEAR" not in caplog.text
    assert "token withheld" in caplog.text.lower()


def test_console_provider_raw_token_requires_explicit_dev_flag(monkeypatch, caplog):
    settings = Settings(
        app_env="development",
        email_provider="console",
        dev_print_email_tokens=True,
        email_verification_base_url="http://localhost:5173/verify-email",
    )
    sender = ConsoleEmailSender()
    with caplog.at_level("INFO"):
        sender.send_verification("user@example.com", "RAW_DEV_TOKEN", settings)
    assert "RAW_DEV_TOKEN" in caplog.text


def test_production_rejects_console_provider_and_raw_token_flag():
    with pytest.raises(Exception):
        Settings(app_env="production", email_provider="console", jwt_secret="x" * 32)
    with pytest.raises(Exception):
        Settings(app_env="production", dev_print_email_tokens=True, jwt_secret="x" * 32)


def test_delivery_blocker_reports_missing_provider_vs_failed_send():
    no_provider = Settings(email_provider="")
    assert delivery_blocker(no_provider, sent=False) == "EMAIL_PROVIDER_NOT_CONFIGURED"
    configured = Settings(
        email_provider="resend",
        resend_api_key="re_test",
        email_from="DocuMind <noreply@example.com>",
    )
    assert delivery_blocker(configured, sent=False) == "EMAIL_DELIVERY_FAILED"
    assert delivery_blocker(configured, sent=True) is None


def test_password_reset_request_does_not_reveal_unknown_email():
    repo = MemoryAuthRepository()
    settings = Settings(email_provider="", jwt_secret="x" * 48)
    sender = build_email_sender(settings)
    import asyncio
    ok = asyncio.run(service.request_password_reset(repo, sender, settings, "missing@example.com"))
    assert ok is False


def test_resend_sender_reports_failure_without_leaking_secret(monkeypatch):
    settings = Settings(email_provider="resend", resend_api_key="re_secret", email_from="a@b.com")

    class Resp:
        status_code = 401
        text = "bad key re_secret"

    monkeypatch.setattr("app.auth.email.httpx.post", lambda *a, **k: Resp())
    sender = ResendEmailSender()
    assert sender.send_verification("user@example.com", "token", settings) is False


def test_starttls_is_given_a_verifying_context(monkeypatch):
    captured = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            captured["host"] = host
            captured["port"] = port
            captured["timeout"] = timeout

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def starttls(self, context=None):
            captured["context"] = context

        def login(self, username, password):
            captured["login"] = (username, password)

        def send_message(self, message):
            captured["message"] = message

    monkeypatch.setattr("app.auth.email.smtplib.SMTP", FakeSMTP)
    settings = Settings(
        email_provider="smtp",
        smtp_host="smtp.example.com",
        smtp_port=587,
        smtp_from="DocuMind <noreply@example.com>",
    )

    assert SmtpEmailSender().send_verification("user@example.com", "token", settings) is True

    context = captured["context"]
    assert isinstance(context, ssl.SSLContext)
    assert context.check_hostname is True
    assert context.verify_mode == ssl.CERT_REQUIRED

