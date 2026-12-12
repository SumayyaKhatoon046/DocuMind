"""Breached-password protection (Batch 1 Task 13) via the HIBP range API.

K-anonymity: only the first 5 hex characters of the password's SHA-1 are sent to
``https://api.pwnedpasswords.com/range/<prefix>``; the full hash (and therefore the
password) never leaves this server. ``Add-Padding: true`` pads the response so its size
does not narrow the candidate set.

Fail-closed contract: when the check is enabled and the service cannot be reached, or
answers unexpectedly, the password change is refused with 503
``PASSWORD_CHECK_UNAVAILABLE`` instead of being accepted unchecked.

Enablement: ``BREACHED_PASSWORD_CHECK_ENABLED`` unset means on in production and off
otherwise (local development/tests must never contact an external service). An explicit
``true``/``false`` always wins, which lets tests exercise the path with a fake transport.
"""
import hashlib
import logging

import httpx

from app.config import Settings
from app.errors import AppError
from app.security.audit import audit_event

logger = logging.getLogger("documind")

_RANGE_URL = "https://api.pwnedpasswords.com/range/"


class BreachCheckUnavailable(Exception):
    """The range service could not answer; callers fail closed with a 503."""


def breach_check_enabled(settings: Settings) -> bool:
    if settings.breached_password_check_enabled is not None:
        return settings.breached_password_check_enabled
    return settings.is_production


def is_breached_in_range(password: str, range_text: str) -> bool:
    """True if `password`'s SHA-1 suffix appears in a range response with a nonzero count."""
    digest = hashlib.sha1(password.encode("utf-8")).hexdigest().upper()
    suffix = digest[5:]
    for line in range_text.splitlines():
        candidate, _, count = line.partition(":")
        if candidate.strip().upper() == suffix:
            try:
                return int(count) > 0
            except ValueError:
                return False
    return False


async def _fetch_range(prefix: str, timeout_seconds: float) -> str:
    """Fetch one range page. Isolated so tests can fake the network at this seam."""
    async with httpx.AsyncClient(timeout=timeout_seconds) as client:
        response = await client.get(
            _RANGE_URL + prefix,
            headers={"Add-Padding": "true", "User-Agent": "DocuMind-password-check"},
        )
    if response.status_code != 200:
        raise BreachCheckUnavailable(f"unexpected status {response.status_code}")
    return response.text


async def ensure_password_not_breached(password: str, settings: Settings) -> None:
    """Refuse a known-breached password; no-op when the check is disabled."""
    if not breach_check_enabled(settings):
        return
    digest = hashlib.sha1(password.encode("utf-8")).hexdigest().upper()
    try:
        range_text = await _fetch_range(digest[:5], settings.breached_password_timeout_seconds)
    except (httpx.HTTPError, OSError, BreachCheckUnavailable):
        audit_event("password_breach_check", "unavailable")
        raise AppError(
            503,
            "PASSWORD_CHECK_UNAVAILABLE",
            "We could not check this password against known data breaches. "
            "Please try again in a moment.",
        ) from None
    if is_breached_in_range(password, range_text):
        audit_event("password_breach_check", "breached")
        raise AppError(
            400,
            "BREACHED_PASSWORD",
            "This password appears in known data breaches. Please choose a different password.",
        )
