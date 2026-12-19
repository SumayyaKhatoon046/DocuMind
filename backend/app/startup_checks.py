"""Checks that run when the server starts (Phase 4).

In production a half-configured server is worse than a server that refuses to start, because
the first visitor would be the one to find out. So in production we check everything up
front and stop with ONE message that lists every problem. In development we only warn.
"""
import logging
import os
import re
import tempfile
from urllib.parse import urlsplit

from app.config import Settings, is_placeholder_database_url
from app.migrations import (
    MigrationError,
    validate_migration_database_url,
    validate_runtime_database_url,
)
from app.rag.embeddings import is_configured
from app.security.integrity import key_status

logger = logging.getLogger("documind")

# An origin is "scheme://host[:port]" and nothing else (no path, no trailing text).
_ORIGIN = re.compile(r"https?://[^/\s*<>]+")
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def _is_local(url: str) -> bool:
    # urlsplit understands bracketed IPv6 hosts (e.g. http://[::1]:5173); splitting on ":"
    # would return "[" instead of the host and wrongly treat an IPv6 local origin as remote.
    return urlsplit(url).hostname in _LOCAL_HOSTS


def _missing_or_placeholder(value: str) -> bool:
    stripped = value.strip()
    return not stripped or stripped.startswith("REPLACE_")


def find_production_problems(settings: Settings) -> list[str]:
    """Return a list of plain-language problems (an empty list means 'good to go')."""
    problems: list[str] = []

    if key_status() != "configured":
        problems.append(
            "INDEX_SIGNING_KEY is missing, still the placeholder, or shorter than 32 characters."
        )
    if not is_configured():
        problems.append("GOOGLE_API_KEY is missing or still the placeholder.")
    if not settings.gemini_text_model.strip():
        problems.append("GEMINI_TEXT_MODEL is empty.")
    if not settings.gemini_embedding_model.strip():
        problems.append("GEMINI_EMBEDDING_MODEL is empty.")

    # --- Day 2: a deployed app must have a real database, token secret and email provider. ---
    if is_placeholder_database_url(settings.database_url):
        problems.append("DATABASE_URL is missing or still a placeholder (PostgreSQL/Neon is required).")
    else:
        try:
            validate_runtime_database_url(settings.database_url, is_production=True)
        except MigrationError as exc:
            problems.append(f"DATABASE_URL: {exc}")

    # Migrations take a session-level advisory lock, which Neon only guarantees on a
    # direct (non-pooler) connection. Production must always configure one; migrations
    # never fall back to the pooled DATABASE_URL.
    direct_dsn = settings.database_url_direct.strip()
    if not direct_dsn:
        problems.append(
            "DATABASE_URL_DIRECT is required in production. Set the direct (non-pooler) "
            "Neon connection string; migrations never fall back to the pooled DATABASE_URL."
        )
    else:
        try:
            validate_migration_database_url(direct_dsn, allow_local=False)
        except MigrationError as exc:
            problems.append(str(exc))
    if _missing_or_placeholder(settings.jwt_secret) or len(settings.jwt_secret.strip()) < 32:
        problems.append("JWT_SECRET is missing, still the placeholder, or shorter than 32 characters.")
    if not settings.email_provider:
        problems.append("EMAIL_PROVIDER is not set (use 'smtp' or 'resend'). No verification email can be sent.")
    elif settings.email_provider == "smtp":
        if _missing_or_placeholder(settings.smtp_host):
            problems.append("SMTP_HOST is missing or still a placeholder.")
        if _missing_or_placeholder(settings.smtp_from):
            problems.append("SMTP_FROM is missing or still a placeholder.")
        if not settings.smtp_use_tls:
            problems.append(
                "SMTP_USE_TLS must be true in production. Unencrypted SMTP is not allowed."
            )
    elif settings.email_provider == "resend":
        if _missing_or_placeholder(settings.resend_api_key):
            problems.append("RESEND_API_KEY is missing or still a placeholder.")
        if _missing_or_placeholder(settings.email_from):
            problems.append("EMAIL_FROM is missing or still a placeholder.")
    for name, value in (
        ("EMAIL_VERIFICATION_BASE_URL", settings.email_verification_base_url),
        ("PASSWORD_RESET_BASE_URL", settings.password_reset_base_url),
    ):
        if not value.strip():
            problems.append(f"{name} is empty.")
        elif not _is_local(value) and not value.startswith("https://"):
            problems.append(f"{name} must use https:// in production.")

    # `model_fields_set` lists the settings that were really provided (environment or .env).
    # The built-in ALLOWED_ORIGINS default is the local dev URL, which is useless in production.
    origins = settings.origins_list
    if "allowed_origins" not in settings.model_fields_set or not origins:
        problems.append(
            "ALLOWED_ORIGINS is not set. List your frontend URL(s), e.g. https://your-app.vercel.app"
        )
    for origin in origins:
        if "*" in origin:
            problems.append('ALLOWED_ORIGINS must list exact URLs. "*" (everyone) is not allowed in production.')
        elif "@" in origin:
            # Never echo the entry: userinfo may carry credentials.
            problems.append(
                "ALLOWED_ORIGINS entries must not contain credentials; use a plain https:// origin."
            )
        elif not _ORIGIN.fullmatch(origin):
            # Deliberately do not echo the submitted value: it is logged at CRITICAL
            # and could contain credential-shaped input pasted by mistake.
            problems.append(
                "ALLOWED_ORIGINS entry is not a plain origin like https://your-app.vercel.app "
                "(scheme and host only: no path, no spaces)."
            )
        elif origin.startswith("http://") and not _is_local(origin):
            problems.append(
                "ALLOWED_ORIGINS entry uses http://. Use https:// for a deployed frontend."
            )

    try:
        settings.storage_path.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=settings.storage_path):
            pass
    except OSError:
        problems.append(
            "The storage folder cannot be written to. Check STORAGE_DIR (and that your disk is mounted there)."
        )
    if settings.storage_backend == "r2":
        required = [
            ("R2_ACCESS_KEY_ID", settings.r2_access_key_id),
            ("R2_SECRET_ACCESS_KEY", settings.r2_secret_access_key),
            ("R2_BUCKET", settings.r2_bucket),
        ]
        if not settings.r2_endpoint.strip():
            # Needed only to derive Cloudflare's endpoint; Filebase and other
            # S3-compatible providers use an explicit endpoint instead.
            required.insert(0, ("R2_ACCOUNT_ID", settings.r2_account_id))
        missing = [
            name for name, value in required if _missing_or_placeholder(value)
        ]
        if missing:
            problems.append("R2 storage is selected but missing: " + ", ".join(missing) + ".")
        if settings.r2_endpoint and not settings.r2_endpoint.startswith("https://"):
            problems.append("R2_ENDPOINT must use https://.")
    worker_values: list[str] = []
    for name in (
        "WEB_CONCURRENCY",
        "GUNICORN_WORKERS",
        "UVICORN_WORKERS",
        "GUNICORN_CMD_ARGS",
    ):
        raw = os.environ.get(name, "").strip()
        if not raw:
            continue
        counts = re.findall(r"(?:--workers|-w)\s*=?\s*(\d+)", raw)
        if counts:
            worker_values.extend(f"{name}={value}" for value in counts)
        elif raw.isdigit():
            worker_values.append(f"{name}={raw}")
    if any(int(item.split("=", 1)[1]) > 1 for item in worker_values):
        problems.append(
            "Multi-worker configuration detected ("
            + ", ".join(worker_values)
            + "). Session gates, the worker registry and rate limiters are process-local; "
            "this build is supported only with one worker (--workers 1)."
        )
    return problems


def find_production_warnings(settings: Settings) -> list[str]:
    """Non-blocking advisories for an accepted (but limited) production setup.

    These are deliberately separate from `find_production_problems`: a warning means "the
    server will run", not "the configuration is wrong". The free-tier deployment intentionally
    uses temporary local storage, so the operator is told exactly what that costs.
    """
    warnings: list[str] = []
    if settings.storage_backend == "local":
        warnings.append(
            "STORAGE_BACKEND=local: uploaded files, document lists, chunks and search indexes "
            "are kept on the server's temporary disk. They are lost on every restart, redeploy, "
            "crash or free-instance spin-down. Accounts, sessions and ownership records in "
            "PostgreSQL are NOT affected, but users must re-upload their documents."
        )
        if not settings.storage_dir.strip():
            warnings.append(
                "STORAGE_DIR is empty, so production writes inside the application directory. "
                "On Render Free set STORAGE_DIR=/tmp/documind."
            )
    if settings.refresh_cookie_path == "/auth":
        warnings.append(
            "REFRESH_COOKIE_PATH is /auth. Behind a same-origin /api proxy (the Vercel rewrite), "
            "set REFRESH_COOKIE_PATH=/api/auth or the browser will not send the refresh cookie "
            "back and users will be logged out after the 15-minute access token expires."
        )
    if settings.max_file_size_mb > 10 or settings.max_files_per_upload > 1:
        warnings.append(
            f"Upload limits are {settings.max_file_size_mb:g} MB per file and "
            f"{settings.max_files_per_upload} file(s) per upload. The Vercel -> Render proxy "
            "may reject larger requests with 413 before they reach the API. Set "
            "MAX_FILE_SIZE_MB=10 and MAX_FILES_PER_UPLOAD=1 unless you have verified the "
            "deployed upload path."
        )
    return warnings


def run_startup_checks(settings: Settings) -> None:
    """Called once when the app starts. Raises RuntimeError in production if anything is wrong."""
    if not settings.is_production:
        # Development: the Phase 1-3 behaviour (warnings only, requests get a clear 503 later).
        status = key_status()
        if status != "configured":
            logger.warning(
                "INDEX_SIGNING_KEY is %s. Indexes cannot be saved or loaded until it is set. See README.",
                status,
            )
        if not is_configured():
            logger.warning(
                "GOOGLE_API_KEY is not set (or is still the placeholder). "
                "Uploads and chat will be refused until it is. See README."
            )
        if is_placeholder_database_url(settings.database_url):
            logger.warning(
                "DATABASE_URL is not set: auth data will be kept in memory and lost on restart. "
                "Set PostgreSQL/Neon credentials before using accounts for real work."
            )
        if _missing_or_placeholder(settings.jwt_secret) or len(settings.jwt_secret.strip()) < 32:
            logger.warning("JWT_SECRET is missing or invalid; auth endpoints will refuse to issue tokens.")
        if not settings.email_provider:
            logger.warning(
                "EMAIL_PROVIDER is not configured. Signup will work locally but no verification "
                "email will be sent, and the response will say so."
            )
        return

    problems = find_production_problems(settings)
    for warning in find_production_warnings(settings):
        logger.warning("Startup warning: %s", warning)
    if all(_is_local(o) for o in settings.origins_list):
        logger.warning("ALLOWED_ORIGINS only contains localhost. A deployed frontend will be blocked by CORS.")
    if problems:
        for problem in problems:
            logger.critical("Startup check failed: %s", problem)
        raise RuntimeError(
            "DocuMind will not start in production (APP_ENV=production) because of "
            f"{len(problems)} configuration problem(s):\n  - " + "\n  - ".join(problems)
        )
    logger.info("Startup checks passed (APP_ENV=production, version %s).", settings.app_version)
