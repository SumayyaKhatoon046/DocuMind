"""RFC 4226/6238 TOTP codes and MFA secret encryption (Batch 1 Task 14).

Standard library TOTP (HMAC-SHA1, 30-second period, 6 digits, +/-1 step window) so no
new runtime dependency is needed for the codes themselves. Secrets are stored only as
AES-256-GCM ciphertext (``cryptography`` is already pinned in constraints.txt and is now
a direct requirement) under a key derived from ``JWT_SECRET`` with a dedicated domain
separator; rotating ``JWT_SECRET`` therefore also requires re-enrolling MFA secrets
(documented in the runbook), never silently accepts a wrong key: GCM tag verification
fails closed with a 500.

The matched time-step is returned by :func:`verify_totp` so the caller can enforce
single-use codes in the repository (``last_used_step``), defeating replay of a code
inside its 30-90 second validity window.
"""
import base64
import hashlib
import hmac
import os
import secrets
import struct
import time
from urllib.parse import quote

from app.config import Settings
from app.errors import AppError

ISSUER = "DocuMind"
_PERIOD_SECONDS = 30
_DIGITS = 6
_KEY_CONTEXT = b"documind-mfa-v1"
_SECRET_BYTES = 20


def generate_secret() -> str:
    """A fresh base32 TOTP secret (padding stripped, as authenticator apps emit)."""
    return base64.b32encode(secrets.token_bytes(_SECRET_BYTES)).decode("ascii").rstrip("=")


def _decode_secret(secret_b32: str) -> bytes:
    text = secret_b32.strip().upper().replace(" ", "")
    text += "=" * (-len(text) % 8)
    return base64.b32decode(text)


def hotp(secret: bytes, counter: int) -> str:
    digest = hmac.new(secret, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{value % (10 ** _DIGITS):0{_DIGITS}d}"


def totp(secret_b32: str, *, at: float | None = None) -> str:
    counter = int((time.time() if at is None else at) // _PERIOD_SECONDS)
    return hotp(_decode_secret(secret_b32), counter)


def verify_totp(secret_b32: str, code: object, *, at: float | None = None, window: int = 1) -> int | None:
    """Return the matched time-step for a valid code, else None. Window is +/-1 step."""
    if not isinstance(code, str):
        return None
    candidate = code.strip().replace(" ", "").replace("-", "")
    if len(candidate) != _DIGITS or not candidate.isdigit():
        return None
    try:
        secret = _decode_secret(secret_b32)
    except Exception:
        return None
    counter = int((time.time() if at is None else at) // _PERIOD_SECONDS)
    for step in (counter, counter - 1, counter + 1)[: 1 + 2 * window]:
        if step < 0:
            continue
        if hmac.compare_digest(hotp(secret, step), candidate):
            return step
    return None


def provisioning_uri(secret_b32: str, account_email: str) -> str:
    label = quote(f"{ISSUER}:{account_email}", safe="")
    return (
        f"otpauth://totp/{label}"
        f"?secret={quote(secret_b32, safe='')}&issuer={quote(ISSUER, safe='')}"
        f"&algorithm=SHA1&digits={_DIGITS}&period={_PERIOD_SECONDS}"
    )


def _encryption_key(settings: Settings) -> bytes:
    secret = settings.jwt_secret.strip()
    if not secret or secret.startswith("REPLACE_") or len(secret) < 32:
        raise AppError(
            503,
            "AUTH_SECRET_NOT_CONFIGURED",
            "The server is missing a valid JWT_SECRET. The administrator must set it (see README).",
        )
    return hashlib.sha256(_KEY_CONTEXT + b":" + secret.encode("utf-8")).digest()


def encrypt_secret(secret_b32: str, settings: Settings) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(12)
    ciphertext = AESGCM(_encryption_key(settings)).encrypt(
        nonce, secret_b32.encode("utf-8"), _KEY_CONTEXT
    )
    return base64.b64encode(nonce + ciphertext).decode("ascii")


def decrypt_secret(encrypted: str, settings: Settings) -> str:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    try:
        raw = base64.b64decode(encrypted.encode("ascii"))
        return AESGCM(_encryption_key(settings)).decrypt(
            raw[:12], raw[12:], _KEY_CONTEXT
        ).decode("utf-8")
    except (InvalidTag, ValueError):
        raise AppError(
            500,
            "MFA_SECRET_UNREADABLE",
            "Two-factor sign-in is not available right now. Please contact support.",
        ) from None
