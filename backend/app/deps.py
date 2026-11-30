"""Shared request dependencies. Used by upload/chat/documents from Phase 2 on."""
import uuid

from fastapi import Depends, Header, Request

from app.auth.deps import AuthContext, get_optional_auth_context
from app.errors import AppError


def get_session_id(x_session_id: str | None = Header(default=None)) -> str:
    """Validate the X-Session-ID header (must be a UUID v4). Returns it in canonical form.

    Canonical form matters: the value becomes a folder name, so we never use raw input.
    """
    if not x_session_id:
        raise AppError(400, "MISSING_SESSION_ID", "The X-Session-ID header is required.")
    try:
        parsed = uuid.UUID(x_session_id)
    except ValueError:
        raise AppError(400, "INVALID_SESSION_ID", "X-Session-ID must be a valid UUID.")
    if parsed.version != 4:
        raise AppError(400, "INVALID_SESSION_ID", "X-Session-ID must be a UUID v4.")
    return str(parsed)


async def get_owner_namespace(
    request: Request,
    session_id: str = Depends(get_session_id),
    auth: AuthContext | None = Depends(get_optional_auth_context),
) -> str:
    """Return the storage namespace for this request.

    The X-Session-ID header is preserved from Day 1. In production it must belong to the
    signed-in user, so account B cannot read account A's documents by guessing/copying a
    session ID. In development it still works on its own, as before.
    """
    if auth is not None and auth.session_id != session_id:
        raise AppError(403, "SESSION_OWNERSHIP_MISMATCH", "That session belongs to another user.")
    return session_id
