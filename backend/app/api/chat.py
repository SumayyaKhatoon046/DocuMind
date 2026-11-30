"""POST /chat: ask one question about this session's documents (single turn, no memory)."""
import asyncio

from fastapi import APIRouter, Depends, Request

from app.deps import get_owner_namespace
from app.schemas import ChatRequest, ChatResponse
from app.services import chat as service

router = APIRouter(tags=["chat"])


def chat_rate_limit(request: Request, session_id: str = Depends(get_owner_namespace)) -> str:
    """Dependency (Phase 4): every question costs Gemini quota, so count it (429 when too many).

    Order matters: the per-session limit is checked first, so one busy session cannot use up
    the shared ceiling for everybody else.
    """
    request.app.state.chat_limiter.check(session_id)
    request.app.state.global_limiter.check("all-sessions")
    return session_id


@router.post("/chat", response_model=ChatResponse)
async def chat(body: ChatRequest, session_id: str = Depends(chat_rate_limit)):
    """Order of checks: session header (dependency) -> question -> documents -> Gemini."""
    question = service.validate_question(body.question)
    return await asyncio.to_thread(service.answer_question, session_id, question)
