"""Document endpoints. Every route needs a valid X-Session-ID and touches only that
session's namespace. Ownership is checked in the database BEFORE any stored object is read
or deleted; another user's document is always reported as 404."""
from fastapi import APIRouter, BackgroundTasks, Depends, File, Request, UploadFile

from app.deps import RequestContext, get_request_context
from app.errors import AppError
from app.schemas import (
    DeleteResponse,
    DocumentListResponse,
    DocumentResponse,
    StatusResponse,
    DocumentOut,
)
from app.services import documents as service
from app.services.deletion import delete_owned_document, purge_owned_document
from app.services.document_repo import DocumentRepository, get_document_repository
from app.services.paths import parse_document_id
from app.security.audit import audit_event
from app.services.workers import WorkerContext, run_tracked_thread
from app.storage.artifacts import ArtifactStore, get_artifact_store

router = APIRouter(prefix="/documents", tags=["documents"])


def _not_found() -> AppError:
    return AppError(404, "DOCUMENT_NOT_FOUND", "Document not found.")


async def upload_rate_limit(
    request: Request, context: RequestContext = Depends(get_request_context)
) -> RequestContext:
    """Count this upload against the user's (or dev session's) per-minute allowance (429).

    Uploads also use the shared ceiling because every upload triggers Gemini calls.
    """
    rate_key = f"user:{context.user_id}" if context.user_id else context.session_id
    request.app.state.upload_limiter.check(rate_key)
    request.app.state.global_limiter.check("all-sessions")
    return context


@router.post("/upload", status_code=201, response_model=DocumentListResponse)
async def upload_documents(
    background_tasks: BackgroundTasks,
    request: Request,
    files: list[UploadFile] = File(..., description="One or more .pdf / .docx files"),
    context: RequestContext = Depends(upload_rate_limit),
):
    repository = await get_document_repository(request)
    artifacts = await get_artifact_store(request)
    documents: list[DocumentOut] = await service.save_uploads(
        context.session_id,
        files,
        user_id=context.user_id,
        document_repo=repository,
        artifact_store=artifacts,
    )
    for doc in documents:
        background_tasks.add_task(
            service.process_document,
            context.session_id,
            doc.document_id,
            context.user_id,
            artifacts,
            repository,
        )
    return {"documents": documents}


@router.get("", response_model=DocumentListResponse)
async def list_documents(
    request: Request, context: RequestContext = Depends(get_request_context)
):
    repository = await get_document_repository(request)
    artifacts = await get_artifact_store(request)
    if context.user_id is None:
        # Anonymous callers are identified by the session header alone.
        grouped: dict[str, list] = {context.session_id: await repository.list(context.session_id, None)}
    else:
        # A signed-in user sees every document they own, across all of their login sessions.
        grouped = {}
        for record in await repository.list_for_user(context.user_id):
            grouped.setdefault(record.session_id, []).append(record)
    documents: list[DocumentOut] = []
    for sid in sorted(grouped):
        allowed = {record.document_id for record in grouped[sid]}
        expired_sink: list[DocumentOut] = []
        session_docs = await run_tracked_thread(
            "artifact-read",
            service.list_documents,
            sid,
            context=WorkerContext(session_id=sid),
            user_id=context.user_id,
            artifact_store=artifacts,
            expired_sink=expired_sink,
        )
        # Persist restart-interrupted expiries (newly collected, plus any an earlier
        # best-effort sync missed) so the repository row matches the registry the
        # caller is about to see. Scoped by session+owner inside update_status.
        known_statuses = {record.document_id: record.status for record in grouped[sid]}
        await service.sync_interrupted_documents(
            repository,
            [(sid, doc) for doc in expired_sink]
            + [(sid, doc) for doc in service.interrupted_candidates(session_docs, known_statuses)],
            user_id=context.user_id,
        )
        documents.extend(doc for doc in session_docs if doc.document_id in allowed)
    return {"documents": documents}


async def _owned_document(
    request: Request, context: RequestContext, document_id: str
) -> tuple[DocumentRepository, ArtifactStore, object, object]:
    repository = await get_document_repository(request)
    artifacts = await get_artifact_store(request)
    # UUIDs are case-insensitive in URLs; the repository stores the canonical lowercase form.
    # The service normalises later, so the ownership pre-check must normalise too.
    document_id = parse_document_id(document_id)
    if context.user_id is None:
        record = await repository.get(context.session_id, document_id, None)
    else:
        # Ownership is user-scoped: a document stays reachable after a re-login even though
        # it was stored under an older auth session's folder.
        record = await repository.get_for_user(context.user_id, document_id)
    if record is None:
        raise _not_found()
    expired_sink: list[DocumentOut] = []
    document = await run_tracked_thread(
        "artifact-read",
        service.get_document,
        record.session_id,
        document_id,
        context=WorkerContext(
            session_id=record.session_id, document_id=document_id
        ),
        user_id=context.user_id,
        artifact_store=artifacts,
        expired_sink=expired_sink,
    )
    # Same interrupted-expiry sync as the list route (covers get + status reads).
    await service.sync_interrupted_documents(
        repository,
        [(record.session_id, doc) for doc in expired_sink]
        + [
            (record.session_id, doc)
            for doc in service.interrupted_candidates(
                [document], {record.document_id: record.status}
            )
        ],
        user_id=context.user_id,
    )
    return repository, artifacts, record, document


@router.get("/{document_id}", response_model=DocumentResponse)
async def get_document(
    document_id: str, request: Request, context: RequestContext = Depends(get_request_context)
):
    _, _, _, document = await _owned_document(request, context, document_id)
    return {"document": document}


@router.get("/{document_id}/status", response_model=StatusResponse)
async def get_status(
    document_id: str, request: Request, context: RequestContext = Depends(get_request_context)
):
    _, _, _, doc = await _owned_document(request, context, document_id)
    return StatusResponse(
        document_id=doc.document_id, status=doc.status, error_code=doc.error_code, error=doc.error
    )


@router.delete("/{document_id}", response_model=DeleteResponse)
async def delete_document(
    document_id: str, request: Request, context: RequestContext = Depends(get_request_context)
):
    repository = await get_document_repository(request)
    artifacts = await get_artifact_store(request)
    # DB-only ownership preflight. Do NOT hydrate the registry here: ensure_session() would
    # overwrite in-flight local state with the older R2 copy before the deletion barrier.
    document_id = parse_document_id(document_id)
    if context.user_id is None:
        record = await repository.get(context.session_id, document_id, None)
    else:
        record = await repository.get_for_user(context.user_id, document_id)
    if record is None:
        raise _not_found()
    canonical_id = await delete_owned_document(
        record.session_id, document_id, context.user_id, repository, artifacts
    )
    return DeleteResponse(deleted=True, document_id=canonical_id)


@router.delete("/{document_id}/purge", response_model=DeleteResponse)
async def purge_document(
    document_id: str, request: Request, context: RequestContext = Depends(get_request_context)
):
    """Owner-authorized recovery: remove an unrecoverable document record from DB and cache."""
    repository = await get_document_repository(request)
    artifacts = await get_artifact_store(request)
    document_id = parse_document_id(document_id)
    if context.user_id is None:
        record = await repository.get(context.session_id, document_id, None)
    else:
        record = await repository.get_for_user(context.user_id, document_id)
    if record is None:
        raise _not_found()
    canonical_id = await purge_owned_document(
        record.session_id, document_id, context.user_id, repository, artifacts
    )
    audit_event(
        "document_purge", "success",
        actor_id=context.user_id, session_id=record.session_id, reason="owner_recovery",
    )
    return DeleteResponse(deleted=True, document_id=canonical_id)
