"""Single-use MFA recovery codes (Batch 5 Group 3C).

Codes are generated once when TOTP enrolment is confirmed and returned to the
authenticated owner in that single response. Only domain-separated
HMAC-SHA256 hashes are ever stored, so a database leak alone yields nothing
usable without ``JWT_SECRET``. Each code carries ~80 bits of entropy
(16 base32 characters), which is what makes fast-hash storage safe here --
unlike human passwords, these are random secrets, not chosen credentials.
"""
import base64
import hashlib
import hmac
import re
import secrets

from app.config import Settings
from app.errors import AppError

RECOVERY_CODE_COUNT = 10
_KEY_CONTEXT = b"documind-mfa-recovery-v1"
_RAW_RE = re.compile(r"^[A-Z2-7]{16}$")


def _hashing_key(settings: Settings) -> bytes:
    secret = settings.jwt_secret.strip()
    if not secret or secret.startswith("REPLACE_") or len(secret) < 32:
        raise AppError(
            503,
            "AUTH_SECRET_NOT_CONFIGURED",
            "The server is missing a valid JWT_SECRET. The administrator must set it (see README).",
        )
    return hashlib.sha256(_KEY_CONTEXT + b":" + secret.encode("utf-8")).digest()


def generate_recovery_codes(count: int = RECOVERY_CODE_COUNT) -> list[str]:
    """Return `count` fresh plaintext codes, formatted in groups for transcription."""
    codes: list[str] = []
    for _ in range(count):
        raw = base64.b32encode(secrets.token_bytes(10)).decode("ascii").rstrip("=")
        codes.append("-".join(raw[i : i + 4] for i in range(0, len(raw), 4)))
    return codes


def normalize_recovery_code(value: object) -> str | None:
    """Canonical form of a presented code, or None when it cannot be one."""
    if not isinstance(value, str):
        return None
    candidate = value.strip().upper().replace(" ", "").replace("-", "")
    if not _RAW_RE.fullmatch(candidate):
        return None
    return candidate


def hash_recovery_code(normalized_code: str, settings: Settings) -> str:
    return hmac.new(
        _hashing_key(settings), normalized_code.encode("ascii"), hashlib.sha256
    ).hexdigest()


def hash_recovery_codes(codes: list[str], settings: Settings) -> list[str]:
    key = _hashing_key(settings)
    hashes: list[str] = []
    for code in codes:
        normalized = normalize_recovery_code(code)
        if normalized is None:  # pragma: no cover - server-generated codes always normalize
            continue
        hashes.append(
            hmac.new(key, normalized.encode("ascii"), hashlib.sha256).hexdigest()
        )
    return hashes
