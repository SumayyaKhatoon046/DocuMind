"""POST /chat: ask one question about this session's documents (single turn, no memory)."""
from fastapi import APIRouter, Depends, Request

from app.deps import RequestContext, get_request_context
from app.schemas import ChatRequest, ChatResponse
from app.services import chat as service
from app.services import documents as document_service
from app.services.document_repo import get_document_repository
from app.services.workers import WorkerContext, run_tracked_thread
from app.storage.artifacts import get_artifact_store

router = APIRouter(tags=["chat"])


def chat_rate_limit(
    request: Request, context: RequestContext = Depends(get_request_context)
) -> RequestContext:
    """Dependency (Phase 4): every question costs Gemini quota, so count it (429 when too many).

    Order matters: the per-user (or dev session) limit is checked first, so one busy caller
    cannot use up the shared ceiling for everybody else.
    """
    rate_key = f"user:{context.user_id}" if context.user_id else context.session_id
    request.app.state.chat_limiter.check(rate_key)
    request.app.state.global_limiter.check("all-sessions")
    return context


@router.post("/chat", response_model=ChatResponse)
async def chat(request: Request, body: ChatRequest, context: RequestContext = Depends(chat_rate_limit)):
    """Order of checks: session header (dependency) -> question -> documents -> Gemini."""
    question = service.validate_question(body.question)
    artifacts = await get_artifact_store(request)
    repository = await get_document_repository(request)
    # A signed-in user searches every login session they own; anonymous callers stay
    # scoped to the single X-Session-ID they presented.
    scope = await service.owned_sessions(context.session_id, context.user_id, repository)
    # Documents expired as interrupted inside the worker thread are collected here and
    # synced to the repository afterwards (best-effort: the answer must not be lost over
    # a status sync, and the next document read retries any missed row).
    expired: list = []
    response = await run_tracked_thread(
        "chat",
        service.answer_question,
        context.session_id,
        question,
        context=WorkerContext(session_id=context.session_id),
        user_id=context.user_id,
        artifact_store=artifacts,
        scope=scope,
        expired_sink=expired,
    )
    await document_service.sync_interrupted_documents(
        repository, expired, user_id=context.user_id, best_effort=True
    )
    return response
