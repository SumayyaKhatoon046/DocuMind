import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware


from app.api import auth, chat, documents, health
from app.auth.backoff import LoginBackoff
from app.auth.email import build_email_sender
from app.auth.repository import build_repository
from app.auth.tokens import CSRF_HEADER
from app.config import get_settings
from app.errors import register_error_handlers
from app.logging_config import configure_logging
from app.security.body_limit import BodySizeLimitMiddleware
from app.security.cache_control import NoStoreMiddleware
from app.security.rate_limit import RateLimiter
from app.security.headers import SecurityHeadersMiddleware
from app.services.document_repo import build_document_repository
from app.services.workers import get_worker_registry
from app.startup_checks import run_startup_checks

logger = logging.getLogger("documind")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Development: warnings only (as in Phase 1-3). Production: refuse to start if anything
    # important is missing or still a placeholder (see app/startup_checks.py).
    settings = get_settings()
    run_startup_checks(settings)
    workers = get_worker_registry()
    workers.start()
    repository = build_repository(settings)
    document_repository = build_document_repository(settings)
    app.state.auth_repository = repository
    app.state.document_repository = document_repository
    app.state.email_sender = build_email_sender(settings)
    try:
        yield
    finally:
        # Stop accepting new tracked work, then wait for the real threads/jobs to finish.
        # A timed-out drain leaves the registry non-accepting and its records intact.
        workers.begin_shutdown()
        try:
            drained = await workers.drain(settings.worker_shutdown_timeout_seconds)
        finally:
            await repository.close()
            await document_repository.close()
        if not drained:
            raise RuntimeError(
                "Tracked workers did not drain during shutdown; "
                "see WORKER_DRAIN_TIMEOUT in the logs."
            )


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings)
    # In production the interactive docs (/docs, /redoc, /openapi.json) are switched off:
    # they describe every route to anyone who asks. They stay on for local development.
    docs_off = {"docs_url": None, "redoc_url": None, "openapi_url": None} if settings.is_production else {}
    app = FastAPI(title="DocuMind API", version=settings.app_version, lifespan=lifespan, **docs_off)
    app.state.upload_limiter = RateLimiter(settings.upload_rate_limit_per_minute, 60)
    # Phase 4: /chat limits. One counter per session, plus one shared by all sessions together.
    app.state.chat_limiter = RateLimiter(
        settings.chat_rate_limit_per_minute,
        60,
        message=(
            "You are asking questions too quickly. Please wait a minute and try again "
            f"(limit: {settings.chat_rate_limit_per_minute} per minute)."
        ),
    )
    app.state.global_limiter = RateLimiter(
        settings.global_ai_rate_limit_per_minute,
        60,
        message="DocuMind is very busy right now. Please try again in a minute.",
    )
    # Day 2: auth endpoints spend argon2 time and may send email, so they have separate,
    # tight limits that cannot be bypassed with new session IDs.
    # The per-client bucket prefers X-Session-ID (see app/auth/deps.py), so unrelated users
    # behind one Vercel/Render proxy no longer share a single bucket.
    app.state.auth_client_limiter = RateLimiter(
        settings.auth_ip_rate_limit_per_minute,
        60,
        message="Too many authentication requests. Please wait a minute and try again.",
    )
    app.state.auth_peer_ip_limiter = RateLimiter(
        settings.auth_peer_ip_rate_limit_per_minute,
        60,
        message="Too many authentication requests from this network. Please wait a minute and try again.",
    )
    app.state.auth_email_limiter = RateLimiter(
        settings.auth_email_rate_limit_per_minute,
        60,
        message="Too many requests for this email address. Please wait a minute and try again.",
    )
    # One shared ceiling across every auth request. It bounds abuse when a client rotates
    # its session ID, while staying well above normal refresh/login traffic.
    app.state.auth_global_limiter = RateLimiter(
        settings.auth_global_rate_limit_per_minute,
        60,
        message="DocuMind is receiving too many sign-in attempts. Please try again in a minute.",
    )
    # Per-user ceiling on second-factor attempts within a challenge window.
    app.state.mfa_attempt_limiter = RateLimiter(
        settings.mfa_attempt_limit_per_minute,
        60,
        message="Too many two-factor attempts. Please wait a minute and try again.",
    )
    # Task 12: progressive per-account login backoff on top of the fixed-window limits.
    app.state.login_backoff = LoginBackoff(
        threshold=settings.login_backoff_threshold,
        base_seconds=settings.login_backoff_base_seconds,
        max_seconds=settings.login_backoff_max_seconds,
    )
    # Middleware order: the one added LAST is outermost. CORS must wrap the size limiter so
    # that even a 413 response carries the CORS headers the browser needs to read it.
    # /chat only carries a short question, so it gets a much smaller body limit than uploads.
    auth_path_limits = {
        f"/auth/{name}": 16_384
        for name in (
            "signup",
            "login",
            "verify-email",
            "resend-verification",
            "request-password-reset",
            "reset-password",
            "refresh",
            "logout",
        )
    }
    app.add_middleware(
        BodySizeLimitMiddleware,
        max_body_bytes=settings.max_request_body_bytes,
        path_limits={"/chat": settings.max_chat_body_bytes, **auth_path_limits},
        prefix_limits={"/auth/": 16_384},
    )
    if settings.is_production:
        app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.origins_list,
        allow_credentials=True,  # the refresh token is an HttpOnly cookie
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "Authorization", "X-Session-ID", CSRF_HEADER],
    )
    # Added last, so it is outermost: it sees responses from CORS, the size limiter and the
    # error handlers. Unhandled 500s are produced by Starlette's outer ServerErrorMiddleware,
    # so errors.py adds the same header there explicitly.
    app.add_middleware(NoStoreMiddleware)
    register_error_handlers(app)
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(documents.router)
    app.include_router(chat.router)
    return app


app = create_app()
