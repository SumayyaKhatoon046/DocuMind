"""Consistent document deletion across the database, object store and local cache.

Ordering and compensation:
  1. snapshot the current local artifacts (so a failure can restore every store);
  2. remove the document from the local cache and mirror that state to the object store;
  3. delete the stored upload;
  4. delete the ownership row LAST (the database is authoritative).

Any failure before step 4 restores the object store and local cache. If the database delete
fails, the upload and old artifact state are restored, so there is neither an orphaned object
nor a dangling row.
"""
import asyncio

from app.errors import AppError
from app.services import documents as document_service
from app.services.document_repo import DocumentRepository
from app.services.paths import parse_document_id
from app.storage.artifacts import ArtifactStore


def _not_found() -> AppError:
    return AppError(404, "DOCUMENT_NOT_FOUND", "Document not found.")


async def delete_owned_document(
    session_id: str,
    document_id: str,
    user_id: str | None,
    repository: DocumentRepository,
    artifacts: ArtifactStore,
) -> str:
    # UUIDs are case-insensitive in URLs; the repository stores the canonical lowercase form.
    document_id = parse_document_id(document_id)
    record = await repository.get(session_id, document_id, user_id)
    if record is None:
        raise _not_found()

    snapshot = artifacts.snapshot_session(session_id, user_id)
    upload_bytes: bytes | None = None
    if hasattr(artifacts, "_client"):  # R2 store: keep bytes for compensation
        from app.services.paths import upload_path as _upload_path

        candidate = _upload_path(session_id, document_id, record.file_type)
        if candidate.exists():
            upload_bytes = candidate.read_bytes()

    restored = False
    try:
        canonical_id = await asyncio.to_thread(
            document_service.delete_document,
            session_id,
            document_id,
            user_id=user_id,
            artifact_store=artifacts,
        )
        artifacts.persist_session(session_id, user_id)
        artifacts.delete_document(session_id, user_id, document_id, record.file_type)
        deleted = await repository.delete(session_id, document_id, user_id)
        if deleted is None:
            raise _not_found()
        return canonical_id
    except BaseException:
        if not restored:
            artifacts.restore_session(session_id, user_id, snapshot)
            if upload_bytes is not None:
                artifacts.restore_document(
                    session_id, user_id, document_id, record.file_type, upload_bytes
                )
            restored = True
        raise
