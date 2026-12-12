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
import threading
import uuid
import weakref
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
from app.security.audit import audit_event
from app.security.integrity import get_signing_key
from app.security.signed_io import read_signed, write_signed
from app.services.document_repo import DocumentRecord, DocumentRepository
from app.services.locks import scope_activity, session_lock
from app.services.paths import parse_document_id, registry_path, upload_path
from app.services.workers import WorkerContext, get_worker_registry, run_tracked_thread
from app.storage.artifacts import ArtifactStore, LocalArtifactStore
from app.storage.keys import object_key
from app.utils.atomic import json_bytes

logger = logging.getLogger("documind")

REGISTRY_VERSION = 1

# PDF/DOCX structure validation is CPU and memory heavy for hostile files. Bound it per
# process; the permit is acquired inside the tracked worker thread, so cancelling the
# awaiting request cannot release it while the parse is still running.
_UPLOAD_VALIDATION_SLOTS = threading.BoundedSemaphore(2)


def _check_structure_serialized(*args, **kwargs):
    with _UPLOAD_VALIDATION_SLOTS:
        return uploads.check_structure(*args, **kwargs)


_processing_semaphores: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = (
    weakref.WeakKeyDictionary()
)
_processing_semaphores_lock = threading.Lock()


def _processing_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    with _processing_semaphores_lock:
        sem = _processing_semaphores.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(get_settings().max_concurrent_processing_jobs)
            _processing_semaphores[loop] = sem
        return sem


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
        # Session binding (mirrors artifacts._parse_registry and vector_store): a
        # validly-signed registry from ANOTHER session transplanted under this
        # session's keys must be rejected, not served as this session's documents.
        if not isinstance(data, dict) or data.get("session_id") != session_id:
            raise AppError(
                500,
                "INDEX_INTEGRITY_FAILED",
                "Your saved document list could not be read. Please delete and re-upload your documents.",
            )
        return [DocumentOut.model_validate(d) for d in data["documents"]]
    except AppError:
        audit_event(
            "artifact_integrity_failure",
            "failure",
            session_id=session_id,
            reason="integrity_failed",
        )
        raise
    except (ValueError, KeyError, TypeError):
        audit_event(
            "artifact_integrity_failure",
            "failure",
            session_id=session_id,
            reason="integrity_failed",
        )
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


def _expire_stale(docs: list[DocumentOut], expired_sink: list[DocumentOut] | None = None) -> bool:
    """Mark documents stuck in uploaded/processing as failed. Returns True if any changed.

    This happens when the server restarts in the middle of a job: the background task is
    gone but the registry still says "processing". Newly expired documents are appended
    to `expired_sink` when one is given, so the async caller can persist the same
    transition to the document repository (Task 5) instead of leaving the database row
    stuck in "processing" while the registry says "failed".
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
                if expired_sink is not None:
                    expired_sink.append(doc)
    return changed


def _load_fresh(
    session_id: str,
    *,
    user_id: str | None = None,
    artifact_store: ArtifactStore | None = None,
    expired_sink: list[DocumentOut] | None = None,
) -> list[DocumentOut]:
    """Registry with stale jobs expired. Caller must hold the session lock."""
    docs = _load_registry(session_id)
    if _expire_stale(docs, expired_sink):
        _save_registry(session_id, docs)
        (artifact_store or LocalArtifactStore()).persist_session(session_id, user_id)
    return docs


def interrupted_candidates(
    docs, known_statuses: dict[str, str]
) -> list[DocumentOut]:
    """Docs already marked PROCESSING_INTERRUPTED whose repository row is not yet failed.

    Used by async read paths as a self-healing fallback: if an earlier expiry sync was
    lost (e.g. the expiry happened inside chat/upload, whose sync is best-effort), the
    next list/status read re-syncs from the already-persisted registry state.
    """
    return [
        doc
        for doc in docs
        if doc.status == DocumentStatus.FAILED
        and doc.error_code == "PROCESSING_INTERRUPTED"
        and known_statuses.get(doc.document_id) not in (None, DocumentStatus.FAILED.value)
    ]


async def sync_interrupted_documents(
    document_repo: DocumentRepository | None,
    expired,
    *,
    user_id: str | None,
    best_effort: bool = False,
) -> None:
    """Persist registry-side interrupted expiries to the document repository.

    `expired` is an iterable of `(session_id, DocumentOut)` pairs collected from
    `_expire_stale` sinks (and/or `interrupted_candidates`). Each pair is written with the
    same owner/session scoping as every other status update, so a mismatched user or
    session is a no-op in both repositories. Duplicate document IDs are written once.
    With `best_effort`, a failed write is logged (details withheld) and skipped -- the
    caller's main outcome (a chat answer, an upload) must not be lost over a sync that
    the next document read will retry; without it, failures propagate to the caller.
    """
    if document_repo is None:
        return
    seen: set[str] = set()
    for session_id, doc in expired:
        if doc.document_id in seen:
            continue
        seen.add(doc.document_id)
        try:
            await document_repo.update_status(
                session_id,
                doc.document_id,
                user_id,
                status=doc.status.value,
                error_code=doc.error_code,
                error=doc.error,
                updated_at=doc.updated_at,
            )
        except Exception:
            if not best_effort:
                raise
            logger.warning(
                "Could not sync interrupted document status (details withheld)."
            )


def _update(session_id: str, document_id: str, **fields) -> DocumentOut | None:
    """Change fields of one document. Returns None if it no longer exists (was deleted)."""
    with scope_activity(session_id):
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
def list_documents(
    session_id: str,
    *,
    user_id: str | None = None,
    artifact_store: ArtifactStore | None = None,
    expired_sink: list[DocumentOut] | None = None,
) -> list[DocumentOut]:
    with scope_activity(session_id):
        with session_lock(session_id):
            (artifact_store or LocalArtifactStore()).ensure_session(session_id, user_id)
            return _load_fresh(
                session_id,
                user_id=user_id,
                artifact_store=artifact_store,
                expired_sink=expired_sink,
            )


def get_document(
    session_id: str,
    document_id: str,
    *,
    user_id: str | None = None,
    artifact_store: ArtifactStore | None = None,
    expired_sink: list[DocumentOut] | None = None,
) -> DocumentOut:
    document_id = parse_document_id(document_id)
    with scope_activity(session_id):
        with session_lock(session_id):
            (artifact_store or LocalArtifactStore()).ensure_session(session_id, user_id)
            for doc in _load_fresh(
                session_id,
                user_id=user_id,
                artifact_store=artifact_store,
                expired_sink=expired_sink,
            ):
                if doc.document_id == document_id:
                    return doc
    raise _not_found()


def inspect_registry_document(session_id: str, document_id: str) -> DocumentOut | None:
    """Strict registry lookup that distinguishes the two "missing" cases.

    A missing registry FILE is an inconsistent scope (raise); an existing, signed registry
    that simply has no entry for the document returns None. ``_load_registry`` keeps its
    existing tolerant behavior for the rest of the application.
    """
    document_id = parse_document_id(document_id)
    with session_lock(session_id):
        if not registry_path(session_id).exists():
            raise AppError(
                503,
                "SCOPE_INCONSISTENT",
                "The document registry is missing for this session.",
            )
        for doc in _load_registry(session_id):
            if doc.document_id == document_id:
                return doc
    return None


def verify_document_absent(session_id: str, document_id: str) -> None:
    """Raise unless the signed registry exists and no longer contains the document."""
    if inspect_registry_document(session_id, document_id) is not None:
        raise AppError(
            503,
            "SCOPE_INCONSISTENT",
            "The document is still present in the registry after deletion.",
        )


# --------------------------------------------------------------------------- upload
async def save_uploads(
    session_id: str,
    files: list[UploadFile],
    *,
    user_id: str | None = None,
    document_repo: DocumentRepository | None = None,
    artifact_store: ArtifactStore | None = None,
) -> list[DocumentOut]:
    """Validate and store all files, or none of them (all-or-nothing)."""
    settings = get_settings()
    if settings.is_production and not user_id:
        raise AppError(401, "AUTH_REQUIRED", "Sign in to continue.")
    get_signing_key()  # 503 now, not a confusing failure later in the background
    embeddings.ensure_configured()

    if len(files) > settings.max_files_per_upload:
        raise AppError(
            400, "TOO_MANY_FILES", f"You can upload at most {settings.max_files_per_upload} files at once."
        )
    artifacts = artifact_store or LocalArtifactStore()
    # Expiries collected by the pre-check below and by register() are synced to the
    # repository after the new rows are created (best-effort: the next document read
    # retries via interrupted_candidates if a write is lost).
    expired_pre_check: list[DocumentOut] = []
    expired_register: list[DocumentOut] = []
    # C1: count with the SAME user + artifact store + registry as `register`, so the
    # per-session cap isn't checked against an unscoped local store. Ownership unchanged.
    existing = await run_tracked_thread(
        "artifact-read",
        list_documents,
        session_id,
        user_id=user_id,
        artifact_store=artifacts,
        context=WorkerContext(session_id=session_id),
        expired_sink=expired_pre_check,
    )
    if len(existing) + len(files) > settings.max_documents_per_session:
        raise AppError(
            400,
            "DOCUMENT_LIMIT_REACHED",
            f"A session can hold at most {settings.max_documents_per_session} documents. Delete some first.",
        )

    # Hydration happens inside register(), under the activity lease. Doing it here would
    # read/overwrite local artifacts outside the gate.
    saved: list[tuple[DocumentOut, Path]] = []
    try:
        for upload in files:
            kind = uploads.validate_declared_type(upload.filename, upload.content_type)
            display_name = uploads.sanitize_filename(upload.filename)
            document_id = str(uuid.uuid4())
            dest = upload_path(session_id, document_id, kind)  # server-generated path
            # Keep the real extension in the temporary name (document.part.pdf), so the
            # existing PDF/DOCX validators still see the correct type. The file is only
            # moved to its final name after validation succeeds, by an atomic same-dir
            # replace.
            part = dest.with_name(f"{dest.stem}.part{dest.suffix}")
            final_created = False
            try:
                size = await uploads.stream_to_disk(upload, part, kind, settings.max_file_size_bytes)
                pages = await run_tracked_thread(
                    "upload-validate",
                    _check_structure_serialized,
                    kind,
                    part,
                    context=WorkerContext(
                        session_id=session_id, document_id=document_id
                    ),
                    max_pdf_pages=settings.max_pdf_pages,
                    docx_max_entries=settings.docx_max_zip_entries,
                    docx_max_uncompressed_bytes=settings.docx_max_uncompressed_mb * 1024 * 1024,
                    docx_max_ratio=settings.docx_max_compression_ratio,
                )
                # Never replace an unrelated existing file. O_EXCL reserves the final name
                # atomically (a UUID collision or stale unknown object fails closed), then
                # os.replace swaps the validated temporary file in on the same filesystem.
                try:
                    with dest.open("xb"):
                        pass
                except FileExistsError:
                    raise AppError(
                        500,
                        "STORAGE_CONFLICT",
                        "The uploaded file could not be stored safely.",
                    ) from None
                final_created = True
                part.replace(dest)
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
            except AppError as exc:
                part.unlink(missing_ok=True)
                if final_created:
                    dest.unlink(missing_ok=True)
                # Tell the user WHICH file was the problem.
                raise AppError(exc.status_code, exc.code, f'"{display_name}": {exc.message}') from None
            except BaseException:
                part.unlink(missing_ok=True)
                if final_created:
                    dest.unlink(missing_ok=True)
                raise
    except BaseException:
        for _, path in saved:  # one bad file cancels the whole request
            path.unlink(missing_ok=True)
        raise

    def register() -> None:
        with scope_activity(session_id):
            with session_lock(session_id):
                artifacts.ensure_session(session_id, user_id)
                docs = _load_fresh(
                    session_id,
                    user_id=user_id,
                    artifact_store=artifacts,
                    expired_sink=expired_register,
                )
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
                artifacts.persist_session(session_id, user_id)
                for record, _ in saved:
                    artifacts.persist_document(session_id, user_id, record.document_id, record.file_type)

    try:
        await run_tracked_thread(
            "upload-register",
            register,
            context=WorkerContext(session_id=session_id),
        )
        if document_repo is not None:
            owner = user_id or session_id  # development has no account; production always has one
            for record, _ in saved:
                await document_repo.create(
                    DocumentRecord(
                        document_id=record.document_id,
                        session_id=session_id,
                        user_id=user_id,
                        filename=record.filename,
                        file_type=record.file_type,
                        size_bytes=record.size_bytes,
                        object_key=object_key(owner, record.document_id, f"upload.{record.file_type}"),
                        status=record.status.value,
                        created_at=record.created_at,
                    )
                )
            # Same-session documents expired above (restart-interrupted jobs) get their
            # repository rows updated too, so PostgreSQL cannot lag the registry.
            await sync_interrupted_documents(
                document_repo,
                [(session_id, doc) for doc in (*expired_pre_check, *expired_register)],
                user_id=user_id,
                best_effort=True,
            )
    except BaseException:
        # Roll back both authoritative stores so a failed request leaves no dangling row.
        if document_repo is not None:
            for record, _ in saved:
                await document_repo.delete(session_id, record.document_id, user_id)
        try:
            with scope_activity(session_id):
                with session_lock(session_id):
                    docs = [
                        d
                        for d in _load_registry(session_id)
                        if d.document_id not in {r.document_id for r, _ in saved}
                    ]
                    _save_registry(session_id, docs)
                    artifacts.persist_session(session_id, user_id)
                for record, path in saved:
                    path.unlink(missing_ok=True)
                    try:
                        artifacts.delete_document(session_id, user_id, record.document_id, record.file_type)
                    except Exception:
                        logger.warning("Could not roll back an uploaded artifact (details withheld).")
                        audit_event(
                            "orphan_cleanup_failure",
                            "failure",
                            actor_id=user_id,
                            session_id=session_id,
                            reason="rollback_upload",
                            document_id=record.document_id,
                        )
        except AppError as cleanup_error:
            if cleanup_error.code != "SCOPE_INCONSISTENT":
                raise
            # The scope is BROKEN: never mutate its registry/R2 state from a rollback.
            # Only remove the local temporary files this request wrote.
            for record, path in saved:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Could not remove a temporary upload (details withheld).")
                    audit_event(
                        "orphan_cleanup_failure",
                        "failure",
                        actor_id=user_id,
                        session_id=session_id,
                        reason="temp_upload_removal",
                        document_id=record.document_id,
                    )
        raise
    return [record for record, _ in saved]


# --------------------------------------------------------------------------- background job
def _extract_and_chunk(session_id: str, record: DocumentOut):
    # Hold an activity lease while the upload is open. A concurrent delete waits instead of
    # unlinking the file underneath the extractor (which is a hard error on Windows).
    with scope_activity(session_id):
        settings = get_settings()
        path = upload_path(session_id, record.document_id, record.file_type)
        units = extraction.extract(
            record.file_type, path, settings.max_pdf_pages, settings.max_extracted_chars
        )
        chunks = chunking.chunk_units(
            units, record.document_id, record.filename, settings.chunk_size, settings.chunk_overlap
        )
        if not chunks:
            raise PipelineError("NO_TEXT_FOUND", "No readable text was found in this document.")
        return chunks


def _finalize(
    session_id: str,
    document_id: str,
    chunks,
    vectors,
    *,
    user_id: str | None = None,
    artifact_store: ArtifactStore | None = None,
) -> None:
    """Add vectors and mark ready in ONE locked step (delete can't sneak in between)."""
    artifacts = artifact_store or LocalArtifactStore()
    with scope_activity(session_id):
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
            artifacts.persist_session(session_id, user_id)


async def process_document(
    session_id: str,
    document_id: str,
    user_id: str | None = None,
    artifact_store: ArtifactStore | None = None,
    document_repo: DocumentRepository | None = None,
) -> None:
    """Background task. Never raises: every outcome is written to the document's status.

    The whole job is bounded per process and tracked. If shutdown starts before it begins,
    it does not mutate anything: the document keeps its uploaded/processing status and the
    existing ``_expire_stale`` recovery marks it failed on the next startup after the timeout.
    """
    registry = get_worker_registry()
    if not registry.accepting:
        logger.warning("Document processing skipped during shutdown: %s", document_id)
        return
    context = WorkerContext(session_id=session_id, document_id=document_id)
    semaphore = _processing_semaphore()
    await semaphore.acquire()
    try:
        if not registry.accepting:
            logger.warning("Document processing skipped during shutdown: %s", document_id)
            return
        async with registry.track_job("document-processing", context):
            record = await run_tracked_thread(
                "document-status",
                _update,
                session_id,
                document_id,
                context=context,
                status=DocumentStatus.PROCESSING,
            )
            if record is None:
                return
            if document_repo is not None:
                await document_repo.update_status(
                    session_id,
                    document_id,
                    user_id,
                    status=DocumentStatus.PROCESSING.value,
                    updated_at=record.updated_at,
                )
            chunks = await run_tracked_thread(
                "document-extract", _extract_and_chunk, session_id, record, context=context
            )
            # The slow, network-bound step runs OUTSIDE the lock so other requests stay responsive.
            vectors = await run_tracked_thread(
                "document-embed",
                embeddings.embed_documents,
                [c.text for c in chunks],
                context=context,
            )
            await run_tracked_thread(
                "document-finalize",
                _finalize,
                session_id,
                document_id,
                chunks,
                vectors,
                context=context,
                user_id=user_id,
                artifact_store=artifact_store,
            )
            if document_repo is not None:
                await document_repo.update_status(
                    session_id,
                    document_id,
                    user_id,
                    status=DocumentStatus.READY.value,
                    chunk_count=len(chunks),
                    updated_at=_now(),
                )
    except (PipelineError, AppError) as exc:
        if getattr(exc, "code", "") == "SERVER_SHUTTING_DOWN":
            logger.warning("Document processing stopped during shutdown: %s", document_id)
            return
        code, message = getattr(exc, "code", "PROCESSING_FAILED"), getattr(exc, "message", str(exc))
        logger.warning("Document %s failed: %s", document_id, code)
        await _mark_failed(
            session_id,
            document_id,
            code,
            message,
            user_id=user_id,
            artifact_store=artifact_store,
            document_repo=document_repo,
        )
    except Exception:
        logger.exception("Unexpected error while processing document %s", document_id)
        await _mark_failed(
            session_id,
            document_id,
            "PROCESSING_FAILED",
            "Something unexpected went wrong while processing this document.",
            user_id=user_id,
            artifact_store=artifact_store,
            document_repo=document_repo,
        )
    finally:
        semaphore.release()


async def _mark_failed(
    session_id: str,
    document_id: str,
    code: str,
    message: str,
    *,
    user_id: str | None = None,
    artifact_store: ArtifactStore | None = None,
    document_repo: DocumentRepository | None = None,
) -> None:
    if not get_worker_registry().accepting:
        logger.warning("Skipping failure update during shutdown: %s", document_id)
        return
    try:
        def _apply() -> None:
            with scope_activity(session_id):
                with session_lock(session_id):
                    docs = _load_registry(session_id)
                    for doc in docs:
                        if doc.document_id == document_id:
                            doc.status = DocumentStatus.FAILED
                            doc.error_code = code
                            doc.error = message
                            doc.updated_at = _now()
                            _save_registry(session_id, docs)
                            (artifact_store or LocalArtifactStore()).persist_session(
                                session_id, user_id
                            )
                            return

        await run_tracked_thread(
            "document-status",
            _apply,
            context=WorkerContext(session_id=session_id, document_id=document_id),
        )
        if document_repo is not None:
            await document_repo.update_status(
                session_id,
                document_id,
                user_id,
                status=DocumentStatus.FAILED.value,
                error_code=code,
                error=message,
                updated_at=_now(),
            )
    except Exception:
        logger.exception("Could not record failure for document %s", document_id)


# --------------------------------------------------------------------------- delete
def delete_document(
    session_id: str,
    document_id: str,
    *,
    user_id: str | None = None,
    artifact_store: ArtifactStore | None = None,
) -> str:
    document_id = parse_document_id(document_id)
    artifacts = artifact_store or LocalArtifactStore()
    # Called only while the deletion barrier is held, so this function must NOT take an
    # activity lease (doing so would deadlock against its own exclusive barrier).
    with session_lock(session_id):
        # C2: pass user + artifact store through; ownership already checked by caller
        # (repository.get(session_id, document_id, user_id)); still 404 if not owner.
        docs = _load_fresh(session_id, user_id=user_id, artifact_store=artifacts)
        doc = next((d for d in docs if d.document_id == document_id), None)
        if doc is None:
            raise _not_found()
        vector_store.remove_document(session_id, document_id)
        upload_path(session_id, document_id, doc.file_type).unlink(missing_ok=True)
        _save_registry(session_id, [d for d in docs if d.document_id != document_id])
        # Mirror the new registry/chunks/index while the local state and R2 are still
        # protected by the same session lock.
        artifacts.persist_session(session_id, user_id)
    return document_id
