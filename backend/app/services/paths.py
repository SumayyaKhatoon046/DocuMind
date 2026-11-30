"""Where things live on disk. Every path is built from server-generated IDs only.

storage/sessions/<session_id>/
    uploads/<document_id>.pdf|docx   the original file (server-generated name)
    documents.json (+ .sig)          list of documents and their status
    chunks.json    (+ .sig)          chunk text + metadata for the search index
    index.faiss    (+ .sig)          the FAISS vector index

Because the session folder is the only place a session's data lives, one session can
never see another's files: isolation comes from the folder layout itself.
"""
import uuid
from pathlib import Path

from app.config import get_settings
from app.errors import AppError


def _canonical_uuid(value: str, what: str) -> str:
    """Re-parse the ID so only a canonical UUID can ever become part of a path."""
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        if what == "document":
            raise AppError(404, "DOCUMENT_NOT_FOUND", "Document not found.")
        raise AppError(400, "INVALID_SESSION_ID", "X-Session-ID must be a valid UUID.")


def session_dir(session_id: str) -> Path:
    return get_settings().storage_path / "sessions" / _canonical_uuid(session_id, "session")


def uploads_dir(session_id: str) -> Path:
    return session_dir(session_id) / "uploads"


def upload_path(session_id: str, document_id: str, kind: str) -> Path:
    if kind not in ("pdf", "docx"):  # never trust 'kind' to build a file name
        raise ValueError("unsupported kind")
    return uploads_dir(session_id) / f"{_canonical_uuid(document_id, 'document')}.{kind}"


def registry_path(session_id: str) -> Path:
    return session_dir(session_id) / "documents.json"


def chunks_path(session_id: str) -> Path:
    return session_dir(session_id) / "chunks.json"


def index_path(session_id: str) -> Path:
    return session_dir(session_id) / "index.faiss"


def parse_document_id(value: str) -> str:
    """For URLs: a malformed ID is simply 'not found' (we reveal nothing about it)."""
    return _canonical_uuid(value, "document")
