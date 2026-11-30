"""HMAC-SHA256 integrity checks for saved index files.

How it is used (Phase 2 onwards): after saving an index file we write a signature next to it
(<file>.sig). Before loading, we recompute and compare. If the signature is missing or does
not match, we refuse to load and ask the user to re-upload.

Safety rules:
  * The key comes only from the INDEX_SIGNING_KEY environment variable (backend only).
  * The key is never logged, returned in an API response, or sent to the frontend.
  * Signatures are compared in constant time.
  * Index files are plain JSON / NumPy / FAISS files. This project never uses Python's
    object-deserialization format, so no unverified file is ever "executed" on load.
"""
import hashlib
import hmac
from pathlib import Path

from app.config import get_settings
from app.errors import AppError

MIN_KEY_LENGTH = 32
PLACEHOLDER_PREFIX = "REPLACE_"


def key_status() -> str:
    """Return 'configured', 'key_missing' or 'key_invalid' (never the key itself)."""
    key = get_settings().index_signing_key.strip()
    if not key:
        return "key_missing"
    if key.startswith(PLACEHOLDER_PREFIX) or len(key) < MIN_KEY_LENGTH:
        return "key_invalid"
    return "configured"


def get_signing_key() -> bytes:
    status = key_status()
    if status == "key_missing":
        raise AppError(
            503,
            "INDEX_SIGNING_KEY_MISSING",
            "The server is missing INDEX_SIGNING_KEY. The administrator must set it (see README).",
        )
    if status == "key_invalid":
        raise AppError(
            503,
            "INDEX_SIGNING_KEY_INVALID",
            "INDEX_SIGNING_KEY is a placeholder or shorter than 32 characters. "
            "The administrator must set a real key (see README).",
        )
    return get_settings().index_signing_key.strip().encode("utf-8")


def compute_signature(data: bytes) -> str:
    return hmac.new(get_signing_key(), data, hashlib.sha256).hexdigest()


def sig_path(path: Path) -> Path:
    return path.with_name(path.name + ".sig")


def sign_file(path: Path) -> None:
    sig_path(path).write_text(compute_signature(path.read_bytes()), encoding="utf-8")


def verify_file(path: Path) -> None:
    """Raise AppError unless the file's signature is present and valid."""
    expected = compute_signature(path.read_bytes()) if path.exists() else None
    sp = sig_path(path)
    stored = sp.read_text(encoding="utf-8").strip() if sp.exists() else None
    if expected is None or stored is None or not hmac.compare_digest(expected, stored):
        raise AppError(
            500,
            "INDEX_INTEGRITY_FAILED",
            "Your saved index failed its integrity check, so it was not loaded. "
            "Please delete and re-upload your documents.",
        )
