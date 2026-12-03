"""Shared request dependencies. Used by upload/chat/documents from Phase 2 on."""
import uuid
from dataclasses import dataclass

from fastapi import Depends, Header, Request

from app.auth.deps import AuthContext, get_optional_auth_context
from app.config import get_settings
from app.errors import AppError


@dataclass(frozen=True)
class RequestContext:
    """The caller's storage namespace plus the authenticated owner, when there is one."""

    session_id: str
    user_id: str | None

    @property
    def is_authenticated(self) -> bool:
        return self.user_id is not None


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


async def get_request_context(
    request: Request,
    session_id: str = Depends(get_session_id),
    auth: AuthContext | None = Depends(get_optional_auth_context),
) -> RequestContext:
    """Return the storage namespace and owner for this request.

    The X-Session-ID header is preserved from Day 1. In production it must belong to the
    signed-in user, so account B cannot read account A's documents by guessing/copying a
    session ID. In development it still works on its own, as before.
    """
    if auth is not None and auth.session_id != session_id:
        raise AppError(403, "SESSION_OWNERSHIP_MISMATCH", "That session belongs to another user.")
    if get_settings().is_production and auth is None:
        raise AppError(401, "AUTH_REQUIRED", "Sign in to continue.")
    return RequestContext(session_id=session_id, user_id=auth.user_id if auth else None)


async def get_owner_namespace(context: RequestContext = Depends(get_request_context)) -> str:
    """Compatibility dependency for routes that only need the session namespace."""
    return context.session_id
