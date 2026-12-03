"""Server-generated object keys for documents.

Keys are always built from canonical UUIDs and a fixed set of file names. Nothing from a
client filename, header or URL can influence a key. Validation is applied again at the
storage boundary as defence in depth.
"""
import re
import uuid
from pathlib import PurePosixPath

from app.errors import AppError

_ALLOWED_NAMES = {
    "upload.pdf",
    "upload.docx",
    "chunks.json",
    "index.faiss",
    "documents.json",
    "chunks.json.sig",
    "index.faiss.sig",
    "documents.json.sig",
}
_HEX = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")


def canonical_uuid(value: str, what: str) -> str:
    try:
        result = str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError):
        raise AppError(404, "DOCUMENT_NOT_FOUND", "Document not found.") from None
    if what == "user":
        return result
    if _HEX.fullmatch(result) is None:
        raise AppError(404, "DOCUMENT_NOT_FOUND", "Document not found.")
    return result


def document_prefix(user_id: str, document_id: str) -> str:
    return f"users/{canonical_uuid(user_id, 'user')}/documents/{canonical_uuid(document_id, 'document')}"


def object_key(user_id: str, document_id: str, name: str) -> str:
    if name not in _ALLOWED_NAMES:
        raise ValueError("unsupported object name")
    return f"{document_prefix(user_id, document_id)}/{name}"


def session_object_key(user_id: str, session_id: str, name: str) -> str:
    """Session-wide index artifacts live beside documents, still under the user's prefix."""
    if name not in ("chunks.json", "index.faiss", "documents.json") and not name.endswith(".sig"):
        raise ValueError("unsupported object name")
    root = (
        f"users/{canonical_uuid(user_id, 'user')}/sessions/"
        f"{canonical_uuid(session_id, 'document')}"
    )
    return f"{root}/{validate_key(name)}"


def validate_key(key: object, *, prefix: str | None = None) -> str:
    """Reject traversal, absolute paths, null bytes and keys outside `prefix`."""
    if not isinstance(key, str) or not key or "\x00" in key or "\\" in key:
        raise AppError(400, "INVALID_OBJECT_KEY", "Invalid object key.")
    if key.startswith("/") or re.match(r"^[A-Za-z]:", key):
        raise AppError(400, "INVALID_OBJECT_KEY", "Invalid object key.")
    parts = key.split("/")
    if any(part in ("", ".", "..") for part in parts) or "%2e" in key.lower():
        raise AppError(400, "INVALID_OBJECT_KEY", "Invalid object key.")
    if PurePosixPath(key).is_absolute():
        raise AppError(400, "INVALID_OBJECT_KEY", "Invalid object key.")
    if prefix is not None:
        root = prefix.rstrip("/")
        if key != root and not key.startswith(root + "/"):
            raise AppError(400, "INVALID_OBJECT_KEY", "Object is outside the caller's prefix.")
    return key
