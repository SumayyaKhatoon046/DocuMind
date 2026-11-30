"""Document endpoints. Every route needs a valid X-Session-ID and only ever touches that
session's own folder, so another session's document is simply "not found" (404)."""
import asyncio

from fastapi import APIRouter, BackgroundTasks, Depends, File, Request, UploadFile

from app.deps import get_owner_namespace
from app.schemas import (
    DeleteResponse,
    DocumentListResponse,
    DocumentResponse,
    StatusResponse,
    DocumentOut,
)
from app.services import documents as service

router = APIRouter(prefix="/documents", tags=["documents"])


def upload_rate_limit(request: Request, session_id: str = Depends(get_owner_namespace)) -> str:
    """Dependency: count this upload against the session's per-minute allowance (429).

    Phase 4: uploads also use the shared ceiling for all sessions together, because every
    upload triggers Gemini embedding calls."""
    request.app.state.upload_limiter.check(session_id)
    request.app.state.global_limiter.check("all-sessions")
    return session_id


@router.post("/upload", status_code=201, response_model=DocumentListResponse)
async def upload_documents(
    background_tasks: BackgroundTasks,
    files: list[UploadFile] = File(..., description="One or more .pdf / .docx files"),
    session_id: str = Depends(upload_rate_limit),
):
    """Validate + store the files, answer 201 right away, process them in the background."""
    documents: list[DocumentOut] = await service.save_uploads(session_id, files)
    for doc in documents:
        background_tasks.add_task(service.process_document, session_id, doc.document_id)
    return {"documents": documents}


@router.get("", response_model=DocumentListResponse)
async def list_documents(session_id: str = Depends(get_owner_namespace)):
    return {"documents": await asyncio.to_thread(service.list_documents, session_id)}


@router.get("/{document_id}", response_model=DocumentResponse)
async def get_document(document_id: str, session_id: str = Depends(get_owner_namespace)):
    return {"document": await asyncio.to_thread(service.get_document, session_id, document_id)}


@router.get("/{document_id}/status", response_model=StatusResponse)
async def get_status(document_id: str, session_id: str = Depends(get_owner_namespace)):
    doc = await asyncio.to_thread(service.get_document, session_id, document_id)
    return StatusResponse(
        document_id=doc.document_id, status=doc.status, error_code=doc.error_code, error=doc.error
    )


@router.delete("/{document_id}", response_model=DeleteResponse)
async def delete_document(document_id: str, session_id: str = Depends(get_owner_namespace)):
    canonical_id = await asyncio.to_thread(service.delete_document, session_id, document_id)
    return DeleteResponse(deleted=True, document_id=canonical_id)
