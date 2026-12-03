"""POST /chat: ask one question about this session's documents (single turn, no memory)."""
import asyncio

from fastapi import APIRouter, Depends, Request

from app.deps import RequestContext, get_request_context
from app.schemas import ChatRequest, ChatResponse
from app.services import chat as service
from app.storage.artifacts import get_artifact_store

router = APIRouter(tags=["chat"])


def chat_rate_limit(
    request: Request, context: RequestContext = Depends(get_request_context)
) -> RequestContext:
    """Dependency (Phase 4): every question costs Gemini quota, so count it (429 when too many).

    Order matters: the per-session limit is checked first, so one busy session cannot use up
    the shared ceiling for everybody else.
    """
    request.app.state.chat_limiter.check(context.session_id)
    request.app.state.global_limiter.check("all-sessions")
    return context


@router.post("/chat", response_model=ChatResponse)
async def chat(request: Request, body: ChatRequest, context: RequestContext = Depends(chat_rate_limit)):
    """Order of checks: session header (dependency) -> question -> documents -> Gemini."""
    question = service.validate_question(body.question)
    artifacts = await get_artifact_store(request)
    return await asyncio.to_thread(
        service.answer_question, context.session_id, question, user_id=context.user_id, artifact_store=artifacts
    )
