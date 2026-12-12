"""Task 3: emailed verification/reset links carry the token in the URL fragment.

The fragment is not sent to the server, is dropped from Referer, and is generally absent
from request logs, so the opaque token never appears in a query string that leaves the
browser. Legacy query links are still accepted by the frontend (covered by the frontend
tests), but the backend never generates one again.
"""
import logging
from urllib.parse import parse_qs, urlsplit

import pytest

from app.auth.email import (
    ConsoleEmailSender,
    ResendEmailSender,
    SmtpEmailSender,
    _link,
)
from app.config import Settings

VERIFY_BASE = "https://app.example.com/verify-email"
RESET_BASE = "https://app.example.com/reset-password"
TOKEN = "opaque-token_value-123"


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        app_env="production",
        email_provider="resend",
        resend_api_key="re_test_key_not_real",
        email_from="DocuMind <noreply@example.com>",
        email_verification_base_url=VERIFY_BASE,
        password_reset_base_url=RESET_BASE,
    )


def _fragment(link: str) -> dict:
    return parse_qs(urlsplit(link).fragment)


def _query(link: str) -> dict:
    return parse_qs(urlsplit(link).query)


def test_verification_link_uses_a_fragment_and_never_a_query_token():
    link = _link(VERIFY_BASE, TOKEN)

    assert urlsplit(link).netloc == "app.example.com"
    assert urlsplit(link).path == "/verify-email"
    assert _fragment(link)["token"] == [TOKEN]
    assert "token" not in _query(link)
    assert link == f"{VERIFY_BASE}#token={TOKEN}"


def test_reset_link_uses_a_fragment_and_never_a_query_token():
    link = _link(RESET_BASE, TOKEN)

    assert _fragment(link)["token"] == [TOKEN]
    assert "token" not in _query(link)
    assert link == f"{RESET_BASE}#token={TOKEN}"


def test_existing_query_is_preserved_and_an_old_fragment_is_replaced():
    link = _link("https://app.example.com/verify-email?lang=en#old-fragment", TOKEN)

    assert _query(link) == {"lang": ["en"]}
    assert _fragment(link) == {"token": [TOKEN]}
    assert "old-fragment" not in link


def test_token_is_url_encoded_inside_the_fragment():
    link = _link(VERIFY_BASE, "a b+c/d?e&f")

    assert urlsplit(link).query == ""
    assert _fragment(link)["token"] == ["a b+c/d?e&f"]


def test_resend_provider_puts_the_token_in_the_fragment(monkeypatch):
    captured = {}

    def fake_post(_settings, to, subject, body):
        captured["body"] = body
        return True

    monkeypatch.setattr(ResendEmailSender, "_post", staticmethod(fake_post))
    assert ResendEmailSender().send_verification("user@example.com", TOKEN, _settings())

    assert f"{VERIFY_BASE}#token={TOKEN}" in captured["body"]
    assert f"{VERIFY_BASE}?token=" not in captured["body"]


def test_smtp_provider_puts_the_token_in_the_fragment(monkeypatch):
    captured = {}

    def fake_send(_settings, to, subject, body):
        captured["body"] = body
        return True

    monkeypatch.setattr(SmtpEmailSender, "_send", staticmethod(fake_send))
    assert SmtpEmailSender().send_password_reset("user@example.com", TOKEN, _settings())

    assert f"{RESET_BASE}#token={TOKEN}" in captured["body"]
    assert f"{RESET_BASE}?token=" not in captured["body"]


@pytest.mark.parametrize("base", [VERIFY_BASE, RESET_BASE])
def test_link_building_never_logs_the_token(base, caplog):
    with caplog.at_level(logging.DEBUG):
        link = _link(base, TOKEN)

    assert _fragment(link)["token"] == [TOKEN]
    assert TOKEN not in caplog.text


def test_console_provider_keeps_the_token_out_of_logs_by_default(caplog):
    settings = _settings()
    with caplog.at_level(logging.INFO):
        assert ConsoleEmailSender().send_verification("user@example.com", TOKEN, settings)

    assert TOKEN not in caplog.text
    assert "token withheld" in caplog.text.lower()
