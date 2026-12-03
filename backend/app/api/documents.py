"""Document endpoints. Every route needs a valid X-Session-ID and touches only that
session's namespace. Ownership is checked in the database BEFORE any stored object is read
or deleted; another user's document is always reported as 404."""
import asyncio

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
from app.services.deletion import delete_owned_document
from app.services.document_repo import DocumentRepository, get_document_repository
from app.services.paths import parse_document_id
from app.storage.artifacts import ArtifactStore, get_artifact_store

router = APIRouter(prefix="/documents", tags=["documents"])


def _not_found() -> AppError:
    return AppError(404, "DOCUMENT_NOT_FOUND", "Document not found.")


async def upload_rate_limit(
    request: Request, context: RequestContext = Depends(get_request_context)
) -> RequestContext:
    """Count this upload against the session's per-minute allowance (429).

    Uploads also use the shared ceiling because every upload triggers Gemini calls.
    """
    request.app.state.upload_limiter.check(context.session_id)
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
        )
    return {"documents": documents}


@router.get("", response_model=DocumentListResponse)
async def list_documents(
    request: Request, context: RequestContext = Depends(get_request_context)
):
    repository = await get_document_repository(request)
    artifacts = await get_artifact_store(request)
    owned = await repository.list(context.session_id, context.user_id)
    allowed = {record.document_id for record in owned}
    documents = await asyncio.to_thread(
        service.list_documents, context.session_id, user_id=context.user_id, artifact_store=artifacts
    )
    return {"documents": [doc for doc in documents if doc.document_id in allowed]}


async def _owned_document(
    request: Request, context: RequestContext, document_id: str
) -> tuple[DocumentRepository, ArtifactStore, object, object]:
    repository = await get_document_repository(request)
    artifacts = await get_artifact_store(request)
    # UUIDs are case-insensitive in URLs; the repository stores the canonical lowercase form.
    # The service normalises later, so the ownership pre-check must normalise too.
    document_id = parse_document_id(document_id)
    record = await repository.get(context.session_id, document_id, context.user_id)
    if record is None:
        raise _not_found()
    document = await asyncio.to_thread(
        service.get_document,
        context.session_id,
        document_id,
        user_id=context.user_id,
        artifact_store=artifacts,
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
    repository, artifacts, _, _ = await _owned_document(request, context, document_id)
    canonical_id = await delete_owned_document(
        context.session_id, document_id, context.user_id, repository, artifacts
    )
    return DeleteResponse(deleted=True, document_id=canonical_id)
