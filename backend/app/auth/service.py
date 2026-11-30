"""Auth use cases. No HTTP/cookie details live here; the API layer owns those."""
import logging
from dataclasses import dataclass
from datetime import timedelta

from email_validator import EmailNotValidError, validate_email

from app.auth import passwords, tokens
from app.auth.email import EmailSender, delivery_blocker
from app.auth.repository import (
    AuthRepository,
    DuplicateEmail,
    EmailTokenRecord,
    RefreshRecord,
    SessionRecord,
    UserRecord,
    iso,
    utcnow,
)
from app.config import Settings
from app.errors import AppError

logger = logging.getLogger("documind")


@dataclass(frozen=True)
class IssuedTokens:
    user: UserRecord
    session_id: str
    access_token: str
    refresh_token: str


@dataclass(frozen=True)
class SignupResult(IssuedTokens):
    email_sent: bool
    email_delivery_blocked: str | None
    # Development-only convenience. NEVER included in a production response.
    verification_token: str | None = None


def normalize_email(value: object) -> str:
    if not isinstance(value, str):
        raise AppError(400, "INVALID_EMAIL", "Enter a valid email address.")
    try:
        # Lower-case the whole address: two spellings of the same mailbox must map to one
        # account. Deliverability DNS checks are intentionally off (no external lookup).
        return validate_email(value.strip(), check_deliverability=False).normalized.lower()
    except EmailNotValidError:
        raise AppError(400, "INVALID_EMAIL", "Enter a valid email address.") from None


def checked_password(value: object) -> str:
    try:
        return passwords.validate_password(value)
    except passwords.PasswordPolicyError as exc:
        raise AppError(400, "WEAK_PASSWORD", str(exc)) from None


async def _find_or_none(repo: AuthRepository, email: str) -> UserRecord | None:
    return await repo.get_user_by_email(email)


def _new_access(user: UserRecord, session_id: str, settings: Settings) -> str:
    return tokens.make_access_token(tokens.AccessClaims(user.id, session_id), settings)


def _new_refresh_record(user_id: str, session_id: str, settings: Settings) -> tuple[str, RefreshRecord]:
    now = utcnow()
    raw = tokens.new_opaque_token()
    record = RefreshRecord(
        token_hash=tokens.hash_token(raw),
        user_id=user_id,
        session_id=session_id,
        family_id=tokens.new_uuid(),
        expires_at=iso(now + timedelta(days=settings.refresh_token_ttl_days)),
        created_at=iso(now),
    )
    return raw, record


async def _issue_session(
    repo: AuthRepository, user: UserRecord, settings: Settings
) -> IssuedTokens:
    now = utcnow()
    session = SessionRecord(
        id=tokens.new_uuid(),
        user_id=user.id,
        created_at=iso(now),
        expires_at=iso(now + timedelta(days=settings.refresh_token_ttl_days)),
    )
    await repo.create_session(session)
    raw_refresh, refresh_record = _new_refresh_record(user.id, session.id, settings)
    await repo.create_refresh_token(refresh_record)
    return IssuedTokens(
        user=user,
        session_id=session.id,
        access_token=_new_access(user, session.id, settings),
        refresh_token=raw_refresh,
    )


async def _new_email_token(
    repo: AuthRepository, user: UserRecord, kind: str, settings: Settings
) -> str:
    now = utcnow()
    ttl = (
        timedelta(hours=settings.email_token_ttl_hours)
        if kind == "verify_email"
        else timedelta(minutes=settings.password_reset_ttl_minutes)
    )
    raw = tokens.new_opaque_token()
    await repo.delete_email_tokens(user.id, kind)
    await repo.create_email_token(
        EmailTokenRecord(
            token_hash=tokens.hash_token(raw),
            user_id=user.id,
            kind=kind,  # type: ignore[arg-type]
            expires_at=iso(now + ttl),
            created_at=iso(now),
        )
    )
    return raw


async def signup(
    repo: AuthRepository,
    email_sender: EmailSender,
    settings: Settings,
    email: object,
    password: object,
) -> SignupResult:
    normalized = normalize_email(email)
    checked = checked_password(password)
    now = utcnow()
    user = UserRecord(
        id=tokens.new_uuid(),
        email=normalized,
        password_hash=passwords.hash_password(checked),
        email_verified_at=None,
        created_at=iso(now),
    )
    try:
        await repo.create_user(user)
    except DuplicateEmail:
        # Signup is allowed to say "already registered" (the visitor is claiming that address).
        # Login, resend-verification and password-reset deliberately stay non-committal.
        raise AppError(409, "EMAIL_ALREADY_REGISTERED", "An account with that email already exists.") from None

    issued = await _issue_session(repo, user, settings)
    verification_token = await _new_email_token(repo, user, "verify_email", settings)
    sent = email_sender.send_verification(normalized, verification_token, settings)
    if not sent:
        logger.warning("Signup succeeded but no verification email was delivered (provider unavailable).")
    return SignupResult(
        user=issued.user,
        session_id=issued.session_id,
        access_token=issued.access_token,
        refresh_token=issued.refresh_token,
        email_sent=sent,
        email_delivery_blocked=delivery_blocker(settings, sent=sent),
        verification_token=verification_token if not settings.is_production else None,
    )


async def login(
    repo: AuthRepository, settings: Settings, email: object, password: object
) -> IssuedTokens:
    normalized = normalize_email(email)
    # Password policy is not enforced at login: old/imported hashes may have been created
    # under different rules. We only reject non-text and empty values here.
    if not isinstance(password, str) or not password:
        raise AppError(401, "INVALID_CREDENTIALS", "Invalid email or password.")
    user = await _find_or_none(repo, normalized)
    if user is None:
        passwords.verify_dummy_password(password)
        raise AppError(401, "INVALID_CREDENTIALS", "Invalid email or password.")
    if not passwords.verify_password(user.password_hash, password):
        raise AppError(401, "INVALID_CREDENTIALS", "Invalid email or password.")
    if passwords.needs_rehash(user.password_hash):
        await repo.update_password_hash(user.id, passwords.hash_password(password))
    if not user.email_verified_at:
        raise AppError(403, "EMAIL_NOT_VERIFIED", "Verify your email address before signing in.")
    return await _issue_session(repo, user, settings)


async def verify_email(repo: AuthRepository, raw_token: object) -> None:
    if not isinstance(raw_token, str) or not raw_token:
        raise AppError(400, "INVALID_VERIFICATION_TOKEN", "This verification link is invalid.")
    now = utcnow()
    user_id = await repo.consume_email_token(
        tokens.hash_token(raw_token), "verify_email", iso(now)
    )
    if user_id is None:
        raise AppError(400, "INVALID_VERIFICATION_TOKEN", "This verification link is invalid or has expired.")
    await repo.mark_email_verified(user_id, iso(now))


async def resend_verification(
    repo: AuthRepository, email_sender: EmailSender, settings: Settings, email: object
) -> bool:
    normalized = normalize_email(email)
    user = await _find_or_none(repo, normalized)
    if user is None or user.email_verified_at:
        # Always answer the same way: this endpoint must not reveal whether an account exists.
        return False
    raw = await _new_email_token(repo, user, "verify_email", settings)
    return email_sender.send_verification(normalized, raw, settings)


async def request_password_reset(
    repo: AuthRepository, email_sender: EmailSender, settings: Settings, email: object
) -> bool:
    normalized = normalize_email(email)
    user = await _find_or_none(repo, normalized)
    if user is None:
        return False
    raw = await _new_email_token(repo, user, "password_reset", settings)
    return email_sender.send_password_reset(normalized, raw, settings)


async def reset_password(
    repo: AuthRepository, settings: Settings, raw_token: object, password: object
) -> None:
    if not isinstance(raw_token, str) or not raw_token:
        raise AppError(400, "INVALID_RESET_TOKEN", "This password reset link is invalid.")
    checked = checked_password(password)
    now = utcnow()
    user_id = await repo.consume_email_token(
        tokens.hash_token(raw_token), "password_reset", iso(now)
    )
    if user_id is None:
        raise AppError(400, "INVALID_RESET_TOKEN", "This password reset link is invalid or has expired.")
    await repo.update_password_hash(user_id, passwords.hash_password(checked))
    # A password change ends every existing session and invalidates every refresh token.
    await repo.revoke_all_sessions(user_id, iso(now))


async def refresh(
    repo: AuthRepository, settings: Settings, raw_refresh: str | None
) -> IssuedTokens:
    if not raw_refresh:
        raise AppError(401, "REFRESH_TOKEN_REQUIRED", "Sign in again to continue.")
    now = utcnow()
    raw_new, new_record = _new_refresh_record("", "", settings)
    result = await repo.rotate_refresh_token(
        tokens.hash_token(raw_refresh), new_record, iso(now)
    )
    if result.status == "reuse_detected":
        logger.warning("Refresh-token reuse detected; the user's sessions were revoked.")
        raise AppError(
            401, "SESSION_REUSE_DETECTED", "This session was revoked because a token was reused. Sign in again."
        )
    if result.status == "expired":
        raise AppError(401, "REFRESH_TOKEN_EXPIRED", "Your session expired. Sign in again.")
    if result.status != "ok" or result.user is None or result.session_id is None:
        raise AppError(401, "INVALID_REFRESH_TOKEN", "Sign in again to continue.")
    user = result.user
    if not user.email_verified_at:
        raise AppError(403, "EMAIL_NOT_VERIFIED", "Verify your email address before signing in.")
    return IssuedTokens(
        user=user,
        session_id=result.session_id,
        access_token=_new_access(user, result.session_id, settings),
        refresh_token=raw_new,
    )


async def logout(repo: AuthRepository, raw_refresh: str | None) -> None:
    if not raw_refresh:
        return
    await repo.revoke_refresh_token(tokens.hash_token(raw_refresh), iso(utcnow()))
