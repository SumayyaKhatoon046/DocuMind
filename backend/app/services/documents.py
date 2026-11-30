"""Document lifecycle: save uploads, track status, process in the background, delete.

Flow for an upload request:
  1. validate everything (type, magic bytes, size while streaming, structure)  [request]
  2. register the documents with status "uploaded" and answer 201               [request]
  3. background task per document: processing -> extract -> chunk -> embed ->
     add to FAISS -> ready  (or failed, with a clear message)                   [background]

All writes to a session's files happen under that session's lock.
"""
import asyncio
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import UploadFile

from app.config import get_settings
from app.errors import AppError
from app.processing import chunking, extraction
from app.processing.errors import PipelineError
from app.rag import embeddings, vector_store
from app.schemas import DocumentOut, DocumentStatus
from app.security import uploads
from app.security.integrity import get_signing_key
from app.security.signed_io import read_signed, write_signed
from app.services.locks import session_lock
from app.services.paths import parse_document_id, registry_path, upload_path
from app.utils.atomic import json_bytes

logger = logging.getLogger("documind")

REGISTRY_VERSION = 1


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _not_found() -> AppError:
    # Same answer for "never existed" and "belongs to someone else": IDs can't be probed.
    return AppError(404, "DOCUMENT_NOT_FOUND", "Document not found.")


# --------------------------------------------------------------------------- registry
def _load_registry(session_id: str) -> list[DocumentOut]:
    path = registry_path(session_id)
    if not path.exists():
        return []
    try:
        data = json.loads(read_signed(path))
        return [DocumentOut.model_validate(d) for d in data["documents"]]
    except AppError:
        raise
    except (ValueError, KeyError, TypeError):
        raise AppError(
            500,
            "INDEX_INTEGRITY_FAILED",
            "Your saved document list could not be read. Please delete and re-upload your documents.",
        ) from None


def _save_registry(session_id: str, docs: list[DocumentOut]) -> None:
    payload = {
        "version": REGISTRY_VERSION,
        "session_id": session_id,
        "documents": [d.model_dump(mode="json") for d in docs],
    }
    write_signed(registry_path(session_id), json_bytes(payload))


def _expire_stale(docs: list[DocumentOut]) -> bool:
    """Mark documents stuck in uploaded/processing as failed. Returns True if any changed.

    This happens when the server restarts in the middle of a job: the background task is
    gone but the registry still says "processing".
    """
    limit = timedelta(minutes=get_settings().processing_timeout_minutes)
    now = datetime.now(timezone.utc)
    changed = False
    for doc in docs:
        if doc.status in (DocumentStatus.UPLOADED, DocumentStatus.PROCESSING):
            if now - datetime.fromisoformat(doc.updated_at) > limit:
                doc.status = DocumentStatus.FAILED
                doc.error_code = "PROCESSING_INTERRUPTED"
                doc.error = "Processing was interrupted (the server may have restarted). Please upload again."
                doc.updated_at = _now()
                changed = True
    return changed


def _load_fresh(session_id: str) -> list[DocumentOut]:
    """Registry with stale jobs expired. Caller must hold the session lock."""
    docs = _load_registry(session_id)
    if _expire_stale(docs):
        _save_registry(session_id, docs)
    return docs


def _update(session_id: str, document_id: str, **fields) -> DocumentOut | None:
    """Change fields of one document. Returns None if it no longer exists (was deleted)."""
    with session_lock(session_id):
        docs = _load_registry(session_id)
        for doc in docs:
            if doc.document_id == document_id:
                for key, value in fields.items():
                    setattr(doc, key, value)
                doc.updated_at = _now()
                _save_registry(session_id, docs)
                return doc
    return None


# --------------------------------------------------------------------------- public reads
def list_documents(session_id: str) -> list[DocumentOut]:
    with session_lock(session_id):
        return _load_fresh(session_id)


def get_document(session_id: str, document_id: str) -> DocumentOut:
    document_id = parse_document_id(document_id)
    with session_lock(session_id):
        for doc in _load_fresh(session_id):
            if doc.document_id == document_id:
                return doc
    raise _not_found()


# --------------------------------------------------------------------------- upload
async def save_uploads(session_id: str, files: list[UploadFile]) -> list[DocumentOut]:
    """Validate and store all files, or none of them (all-or-nothing)."""
    settings = get_settings()
    get_signing_key()  # 503 now, not a confusing failure later in the background
    embeddings.ensure_configured()

    if len(files) > settings.max_files_per_upload:
        raise AppError(
            400, "TOO_MANY_FILES", f"You can upload at most {settings.max_files_per_upload} files at once."
        )
    existing = await asyncio.to_thread(list_documents, session_id)
    if len(existing) + len(files) > settings.max_documents_per_session:
        raise AppError(
            400,
            "DOCUMENT_LIMIT_REACHED",
            f"A session can hold at most {settings.max_documents_per_session} documents. Delete some first.",
        )

    saved: list[tuple[DocumentOut, Path]] = []
    try:
        for upload in files:
            kind = uploads.validate_declared_type(upload.filename, upload.content_type)
            display_name = uploads.sanitize_filename(upload.filename)
            document_id = str(uuid.uuid4())
            dest = upload_path(session_id, document_id, kind)  # server-generated path
            try:
                size = await uploads.stream_to_disk(upload, dest, kind, settings.max_file_size_bytes)
                pages = await asyncio.to_thread(
                    uploads.check_structure,
                    kind,
                    dest,
                    max_pdf_pages=settings.max_pdf_pages,
                    docx_max_entries=settings.docx_max_zip_entries,
                    docx_max_uncompressed_bytes=settings.docx_max_uncompressed_mb * 1024 * 1024,
                    docx_max_ratio=settings.docx_max_compression_ratio,
                )
            except AppError as exc:
                dest.unlink(missing_ok=True)
                # Tell the user WHICH file was the problem.
                raise AppError(exc.status_code, exc.code, f'"{display_name}": {exc.message}') from None
            except BaseException:
                dest.unlink(missing_ok=True)
                raise
            now = _now()
            record = DocumentOut(
                document_id=document_id,
                filename=display_name,
                file_type=kind,
                size_bytes=size,
                status=DocumentStatus.UPLOADED,
                page_count=pages,
                created_at=now,
                updated_at=now,
            )
            saved.append((record, dest))
    except BaseException:
        for _, path in saved:  # one bad file cancels the whole request
            path.unlink(missing_ok=True)
        raise

    def register() -> None:
        with session_lock(session_id):
            docs = _load_fresh(session_id)
            # The pre-check above is outside the lock, so concurrent uploads can both pass it.
            # Re-check under the lock before persisting: last writer must not exceed the cap.
            if len(docs) + len(saved) > settings.max_documents_per_session:
                raise AppError(
                    400,
                    "DOCUMENT_LIMIT_REACHED",
                    f"A session can hold at most {settings.max_documents_per_session} documents. Delete some first.",
                )
            docs.extend(record for record, _ in saved)
            _save_registry(session_id, docs)

    try:
        await asyncio.to_thread(register)
    except BaseException:
        for _, path in saved:
            path.unlink(missing_ok=True)
        raise
    return [record for record, _ in saved]


# --------------------------------------------------------------------------- background job
def _extract_and_chunk(session_id: str, record: DocumentOut):
    settings = get_settings()
    path = upload_path(session_id, record.document_id, record.file_type)
    units = extraction.extract(record.file_type, path, settings.max_pdf_pages, settings.max_extracted_chars)
    chunks = chunking.chunk_units(
        units, record.document_id, record.filename, settings.chunk_size, settings.chunk_overlap
    )
    if not chunks:
        raise PipelineError("NO_TEXT_FOUND", "No readable text was found in this document.")
    return chunks


def _finalize(session_id: str, document_id: str, chunks, vectors) -> None:
    """Add vectors and mark ready in ONE locked step (delete can't sneak in between)."""
    with session_lock(session_id):
        docs = _load_registry(session_id)
        doc = next((d for d in docs if d.document_id == document_id), None)
        if doc is None:  # the user deleted it while we were working: do nothing
            return
        vector_store.add_chunks(session_id, chunks, vectors)
        doc.status = DocumentStatus.READY
        doc.chunk_count = len(chunks)
        doc.error = doc.error_code = None
        doc.updated_at = _now()
        _save_registry(session_id, docs)


async def process_document(session_id: str, document_id: str) -> None:
    """Background task. Never raises: every outcome is written to the document's status."""
    try:
        record = await asyncio.to_thread(
            _update, session_id, document_id, status=DocumentStatus.PROCESSING
        )
        if record is None:
            return
        chunks = await asyncio.to_thread(_extract_and_chunk, session_id, record)
        # The slow, network-bound step runs OUTSIDE the lock so other requests stay responsive.
        vectors = await asyncio.to_thread(embeddings.embed_documents, [c.text for c in chunks])
        await asyncio.to_thread(_finalize, session_id, document_id, chunks, vectors)
    except (PipelineError, AppError) as exc:
        code, message = getattr(exc, "code", "PROCESSING_FAILED"), getattr(exc, "message", str(exc))
        logger.warning("Document %s failed: %s", document_id, code)
        await _mark_failed(session_id, document_id, code, message)
    except Exception:
        logger.exception("Unexpected error while processing document %s", document_id)
        await _mark_failed(
            session_id, document_id, "PROCESSING_FAILED",
            "Something unexpected went wrong while processing this document.",
        )


async def _mark_failed(session_id: str, document_id: str, code: str, message: str) -> None:
    try:
        await asyncio.to_thread(
            _update, session_id, document_id,
            status=DocumentStatus.FAILED, error_code=code, error=message,
        )
    except Exception:
        logger.exception("Could not record failure for document %s", document_id)


# --------------------------------------------------------------------------- delete
def delete_document(session_id: str, document_id: str) -> str:
    document_id = parse_document_id(document_id)
    with session_lock(session_id):
        docs = _load_fresh(session_id)
        doc = next((d for d in docs if d.document_id == document_id), None)
        if doc is None:
            raise _not_found()
        vector_store.remove_document(session_id, document_id)
        upload_path(session_id, document_id, doc.file_type).unlink(missing_ok=True)
        _save_registry(session_id, [d for d in docs if d.document_id != document_id])
    return document_id
