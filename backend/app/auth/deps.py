"""FastAPI dependencies shared by the auth routes and the protected document routes."""
import hashlib
import uuid
from dataclasses import dataclass

from fastapi import Header, Request

from app.auth import tokens
from app.auth.email import EmailSender, build_email_sender
from app.auth.repository import AuthRepository, build_repository
from app.auth.tokens import CSRF_HEADER
from app.config import Settings, get_settings
from app.errors import AppError


@dataclass(frozen=True)
class AuthContext:
    user_id: str
    session_id: str
    email: str


async def get_repository(request: Request) -> AuthRepository:
    """One repository per app process. Created lazily so plain TestClients work too."""
    repository = getattr(request.app.state, "auth_repository", None)
    if repository is None:
        settings = get_settings()
        repository = build_repository(settings)
        request.app.state.auth_repository = repository
    return repository


def get_email_sender(request: Request) -> EmailSender:
    sender = getattr(request.app.state, "email_sender", None)
    if sender is None:
        sender = build_email_sender(get_settings())
        request.app.state.email_sender = sender
    return sender


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _canonical_session_id(value: str | None) -> str | None:
    """Return the canonical UUID-v4 string, or None when the header is absent/invalid.

    The frontend sends X-Session-ID on every request. It is a self-made value, so it is not
    an identity, but it is a much finer bucket than a shared proxy IP. Canonicalizing it
    prevents a client from getting a new bucket by changing only letter case.
    """
    if not value:
        return None
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return None
    if parsed.version != 4:
        return None
    return str(parsed)


def client_key(request: Request) -> str:
    """The auth rate-limit bucket for this request.

    Prefer a valid session ID so users behind the same Vercel/Render proxy do not share one
    bucket. Forwarded headers (X-Forwarded-For / X-Real-IP) are deliberately ignored: they
    are client-controlled, and the free stack has no stable trusted-proxy range. The raw
    session ID is hashed so limiter memory never stores it.
    """
    session_id = _canonical_session_id(request.headers.get("X-Session-ID"))
    if session_id is not None:
        digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]
        return f"session:{digest}"
    return f"ip:{client_ip(request)}"


def check_auth_rate_limits(
    request: Request, email_key: str | None = None, *, email_limit: bool = True
) -> None:
    """Three counters, checked cheapest-to-most-expensive first.

    1. per client (session ID, or peer IP as a fallback);
    2. per email/token, only for endpoints that carry a real identity;
    3. one shared global ceiling.

    Refresh and logout pass `email_limit=False`: they carry no email address, and using a
    constant key would put every user in one tiny bucket.
    """
    client_limiter = getattr(request.app.state, "auth_client_limiter", None)
    peer_ip_limiter = getattr(request.app.state, "auth_peer_ip_limiter", None)
    email_limiter = getattr(request.app.state, "auth_email_limiter", None)
    global_limiter = getattr(request.app.state, "auth_global_limiter", None)
    if client_limiter is not None:
        client_limiter.check(client_key(request))
    if peer_ip_limiter is not None:
        peer_ip_limiter.check(f"ip:{client_ip(request)}")
    if email_limit and email_limiter is not None and email_key:
        email_limiter.check(email_key)
    if global_limiter is not None:
        global_limiter.check("all-auth")


def require_csrf(request: Request) -> None:
    # Prefer the secure prefixed cookie, but accept the legacy unprefixed name so an
    # in-flight tab keeps working during the transition. Only these two names count.
    cookie = tokens.read_preferred_cookie(request.cookies, tokens.CSRF_COOKIE_NAMES)
    header = request.headers.get(CSRF_HEADER)
    if not tokens.csrf_matches(cookie, header):
        raise AppError(403, "CSRF_FAILED", "The request is missing a valid CSRF token.")


async def get_optional_auth_context(
    request: Request, authorization: str | None = Header(default=None)
) -> AuthContext | None:
    """Return the authenticated context, or None for legacy development sessions.

    Production NEVER falls back to anonymous access. Development keeps the Day 1
    X-Session-ID-only behaviour so the existing local app and tests still work.
    """
    settings: Settings = get_settings()
    if not authorization:
        if settings.is_production:
            raise AppError(401, "AUTH_REQUIRED", "Sign in to continue.")
        return None
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise AppError(401, "INVALID_ACCESS_TOKEN", "Sign in again to continue.")
    claims = tokens.decode_access_token(parts[1], settings)
    if claims is None:
        raise AppError(401, "INVALID_ACCESS_TOKEN", "Sign in again to continue.")
    repository = await get_repository(request)
    user = await repository.get_user_by_id(claims.user_id)
    session = await repository.get_session(claims.session_id)
    if user is None or session is None or session.user_id != claims.user_id:
        raise AppError(401, "SESSION_EXPIRED", "Your session has ended. Sign in again.")
    if not user.email_verified_at:
        raise AppError(403, "EMAIL_NOT_VERIFIED", "Verify your email address before continuing.")
    return AuthContext(user_id=user.id, session_id=session.id, email=user.email)


async def require_auth_context(
    request: Request, authorization: str | None = Header(default=None)
) -> AuthContext:
    context = await get_optional_auth_context(request, authorization)
    if context is None:
        raise AppError(401, "AUTH_REQUIRED", "Sign in to continue.")
    return context
