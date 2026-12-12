"""Auth use cases. No HTTP/cookie details live here; the API layer owns those."""
import asyncio
import logging
import threading
import weakref
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable

from email_validator import EmailNotValidError, validate_email

from app.auth import passwords, recovery, tokens, totp
from app.auth.backoff import LoginBackoff
from app.auth.breached import ensure_password_not_breached
from app.auth.email import EmailSender, delivery_blocker
from app.auth.repository import (
    AuthRepository,
    DuplicateEmail,
    EmailTokenRecord,
    MfaRecord,
    RefreshRecord,
    SessionRecord,
    UserRecord,
    iso,
    utcnow,
)
from app.config import Settings, get_settings
from app.errors import AppError
from app.security.audit import audit_event
from app.security.rate_limit import RateLimiter
from app.services.workers import WorkerContext, start_tracked_thread

logger = logging.getLogger("documind")

# Argon2 is deliberately expensive (CPU + memory) and email delivery is blocking I/O.
# Bound both per process, per event loop. The permit stays held until the tracked worker
# thread has actually finished, so cancelling an awaiting request can never release it
# early. Acquiring in asyncio (not inside the thread) also keeps the shared thread pool
# from filling with workers that are merely waiting for a permit.
_PASSWORD_LIMIT = 2
_EMAIL_LIMIT = 2
_password_semaphores: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = (
    weakref.WeakKeyDictionary()
)
_email_semaphores: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = (
    weakref.WeakKeyDictionary()
)
_semaphores_lock = threading.Lock()


def _loop_semaphore(
    store: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]",
    limit: int,
) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    with _semaphores_lock:
        semaphore = store.get(loop)
        if semaphore is None:
            semaphore = asyncio.Semaphore(limit)
            store[loop] = semaphore
        return semaphore


async def _run_with_slot(
    kind: str,
    store: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]",
    limit: int,
    fn: Callable[..., Any],
    *args: Any,
) -> Any:
    semaphore = _loop_semaphore(store, limit)
    await semaphore.acquire()
    try:
        handle = start_tracked_thread(kind, fn, *args, context=WorkerContext())
    except BaseException:
        semaphore.release()
        raise
    try:
        return await handle.wait()
    except asyncio.CancelledError:
        # The worker cannot be cancelled; wait for it before the permit is released.
        await handle.wait_for_completion(suppress_errors=True)
        raise
    finally:
        semaphore.release()


async def _hash_password(password: str) -> str:
    return await _run_with_slot(
        "auth-hash", _password_semaphores, _PASSWORD_LIMIT, passwords.hash_password, password
    )


async def _verify_password(password_hash: str, password: str) -> bool:
    return await _run_with_slot(
        "auth-verify",
        _password_semaphores,
        _PASSWORD_LIMIT,
        passwords.verify_password,
        password_hash,
        password,
    )


async def _verify_dummy_password(password: str) -> None:
    await _run_with_slot(
        "auth-verify",
        _password_semaphores,
        _PASSWORD_LIMIT,
        passwords.verify_dummy_password,
        password,
    )


async def _send_email(
    send: Callable[..., Any], email: str, token: str, settings: Settings
) -> bool:
    return await _run_with_slot(
        "auth-email", _email_semaphores, _EMAIL_LIMIT, send, email, token, settings
    )


@dataclass(frozen=True)
class IssuedTokens:
    user: UserRecord
    session_id: str
    access_token: str
    refresh_token: str


@dataclass(frozen=True)
class MfaChallenge:
    """Login first factor passed; a TOTP code is still required before any session exists."""

    user: UserRecord
    challenge_token: str


@dataclass(frozen=True)
class SignupResult:
    """Outcome of a signup attempt.

    ``created``/``email_sent`` are internal diagnostics only: the HTTP layer always returns
    the same neutral body so a caller cannot learn whether the address already exists.
    ``verification_token`` exists for local testing and trusted internal callers; the API
    never includes it.
    """

    created: bool
    user: UserRecord | None
    email_sent: bool
    email_delivery_blocked: str | None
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
    await ensure_password_not_breached(checked, settings)
    # Hash before the existence check so both outcomes perform the same expensive work.
    password_hash = await _hash_password(checked)

    existing = await _find_or_none(repo, normalized)
    if existing is not None:
        # Neutral duplicate: never modify the account, never resend, never reveal it.
        return SignupResult(
            created=False,
            user=existing,
            email_sent=False,
            email_delivery_blocked=None,
        )

    user = UserRecord(
        id=tokens.new_uuid(),
        email=normalized,
        password_hash=password_hash,
        email_verified_at=None,
        created_at=iso(utcnow()),
    )
    try:
        await repo.create_user(user)
    except DuplicateEmail:
        # A concurrent signup for the same address won the race. Treat it exactly like any
        # other existing account: the same neutral outcome, no email and no mutation.
        return SignupResult(
            created=False,
            user=None,
            email_sent=False,
            email_delivery_blocked=None,
        )

    verification_token = await _new_email_token(repo, user, "verify_email", settings)
    sent = await _send_email(
        email_sender.send_verification, normalized, verification_token, settings
    )
    if not sent:
        logger.warning("Signup succeeded but no verification email was delivered (provider unavailable).")
    return SignupResult(
        created=True,
        user=user,
        email_sent=sent,
        email_delivery_blocked=delivery_blocker(settings, sent=sent),
        verification_token=verification_token if not settings.is_production else None,
    )


async def login(
    repo: AuthRepository,
    settings: Settings,
    email: object,
    password: object,
    backoff: LoginBackoff | None = None,
) -> IssuedTokens | MfaChallenge:
    normalized = normalize_email(email)
    # Progressive per-account backoff (Task 12): refuse before any password work while
    # this email is inside its escalating cooldown. Keyed by normalized email whether
    # or not the account exists, so probing unknown addresses is throttled too.
    if backoff is not None:
        try:
            backoff.check(normalized)
        except AppError:
            audit_event("login", "blocked", reason="login_backoff")
            raise
    # Password policy is not enforced at login: old/imported hashes may have been created
    # under different rules. We only reject non-text and empty values here.
    if not isinstance(password, str) or not password:
        if backoff is not None:
            backoff.record_failure(normalized)
        audit_event("login", "failure", reason="invalid_credentials")
        raise AppError(401, "INVALID_CREDENTIALS", "Invalid email or password.")
    user = await _find_or_none(repo, normalized)
    if user is None:
        await _verify_dummy_password(password)
        if backoff is not None:
            backoff.record_failure(normalized)
        audit_event("login", "failure", reason="invalid_credentials")
        raise AppError(401, "INVALID_CREDENTIALS", "Invalid email or password.")
    if not await _verify_password(user.password_hash, password):
        if backoff is not None:
            backoff.record_failure(normalized)
        audit_event("login", "failure", actor_id=user.id, reason="invalid_credentials")
        raise AppError(401, "INVALID_CREDENTIALS", "Invalid email or password.")
    if passwords.needs_rehash(user.password_hash):
        await repo.update_password_hash(user.id, await _hash_password(password))
    if not user.email_verified_at:
        # Correct password but unverified account: not a credential-guessing failure,
        # so it does not feed the backoff counter.
        audit_event("login", "failure", actor_id=user.id, reason="email_not_verified")
        raise AppError(403, "EMAIL_NOT_VERIFIED", "Verify your email address before signing in.")
    if backoff is not None:
        backoff.record_success(normalized)
    # Task 14: with MFA enabled a correct password alone never creates a session.
    mfa = await repo.get_mfa(user.id)
    if mfa is not None and mfa.enabled_at is not None:
        audit_event("login", "mfa_challenge", actor_id=user.id)
        return MfaChallenge(
            user=user,
            challenge_token=tokens.make_mfa_challenge_token(user.id, settings),
        )
    issued = await _issue_session(repo, user, settings)
    audit_event("login", "success", actor_id=user.id, session_id=issued.session_id)
    return issued


async def verify_email(repo: AuthRepository, raw_token: object) -> None:
    if not isinstance(raw_token, str) or not raw_token:
        audit_event("email_verified", "failure", reason="invalid_token")
        raise AppError(400, "INVALID_VERIFICATION_TOKEN", "This verification link is invalid.")
    # One repository transaction: the token is consumed and the account marked verified
    # together, or neither happens.
    verified_user_id = await repo.verify_email_with_token(
        tokens.hash_token(raw_token), iso(utcnow())
    )
    if not verified_user_id:
        audit_event("email_verified", "failure", reason="invalid_token")
        raise AppError(400, "INVALID_VERIFICATION_TOKEN", "This verification link is invalid or has expired.")
    audit_event("email_verified", "success", actor_id=verified_user_id)


async def resend_verification(
    repo: AuthRepository, email_sender: EmailSender, settings: Settings, email: object
) -> bool:
    normalized = normalize_email(email)
    user = await _find_or_none(repo, normalized)
    if user is None or user.email_verified_at:
        # Always answer the same way: this endpoint must not reveal whether an account exists.
        return False
    raw = await _new_email_token(repo, user, "verify_email", settings)
    return await _send_email(email_sender.send_verification, normalized, raw, settings)


async def request_password_reset(
    repo: AuthRepository, email_sender: EmailSender, settings: Settings, email: object
) -> bool:
    normalized = normalize_email(email)
    user = await _find_or_none(repo, normalized)
    if user is None:
        return False
    raw = await _new_email_token(repo, user, "password_reset", settings)
    return await _send_email(email_sender.send_password_reset, normalized, raw, settings)


async def reset_password(
    repo: AuthRepository, settings: Settings, raw_token: object, password: object
) -> None:
    if not isinstance(raw_token, str) or not raw_token:
        audit_event("password_reset", "failure", reason="invalid_token")
        raise AppError(400, "INVALID_RESET_TOKEN", "This password reset link is invalid.")
    checked = checked_password(password)
    # Breach check before hashing/consuming anything: a refused password leaves the
    # reset token usable and every session untouched.
    await ensure_password_not_breached(checked, settings)
    # Hash first: a hashing failure must not consume the token.
    password_hash = await _hash_password(checked)
    # One repository transaction: consume, update the hash and revoke every session.
    reset_user_id = await repo.reset_password_with_token(
        tokens.hash_token(raw_token), password_hash, iso(utcnow())
    )
    if not reset_user_id:
        audit_event("password_reset", "failure", reason="invalid_token")
        raise AppError(400, "INVALID_RESET_TOKEN", "This password reset link is invalid or has expired.")
    audit_event("password_reset", "success", actor_id=reset_user_id)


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
        audit_event(
            "refresh_token_reuse",
            "detected",
            actor_id=result.user_id or (result.user.id if result.user else None),
            session_id=result.session_id,
            reason="rotation_reuse",
        )
        raise AppError(
            401, "SESSION_REUSE_DETECTED", "This session was revoked because a token was reused. Sign in again."
        )
    if result.status == "expired":
        raise AppError(401, "REFRESH_TOKEN_EXPIRED", "Your session expired. Sign in again.")
    if result.status == "rotated_recently":
        # Within the grace window: do not revoke anything and do NOT recover the session.
        raise AppError(
            401,
            "REFRESH_TOKEN_ALREADY_ROTATED",
            "This session was already refreshed. Sign in again.",
        )
    if result.status == "unverified":
        # The repository deliberately did not rotate anything: the same refresh token
        # remains valid and can be used after verification.
        raise AppError(403, "EMAIL_NOT_VERIFIED", "Verify your email address before signing in.")
    if result.status != "ok" or result.user is None or result.session_id is None:
        raise AppError(401, "INVALID_REFRESH_TOKEN", "Sign in again to continue.")
    user = result.user
    if not user.email_verified_at:  # defense in depth for any other rotation path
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


# --------------------------------------------------------------------------- session/account management
async def list_sessions(
    repo: AuthRepository, user_id: str, current_session_id: str
) -> list[tuple[SessionRecord, bool]]:
    sessions = await repo.list_sessions(user_id)
    return [(session, session.id == current_session_id) for session in sessions]


async def revoke_other_sessions(
    repo: AuthRepository, user_id: str, current_session_id: str
) -> int:
    return await repo.revoke_other_sessions(user_id, current_session_id, iso(utcnow()))


async def revoke_selected_session(
    repo: AuthRepository, user_id: str, current_session_id: str, target_session_id: str
) -> None:
    owned = {session.id for session in await repo.list_sessions(user_id)}
    if target_session_id not in owned:
        raise AppError(404, "SESSION_NOT_FOUND", "Session not found.")
    if target_session_id == current_session_id:
        raise AppError(
            400,
            "CANNOT_REVOKE_CURRENT",
            "Use the normal sign-out button to end this session.",
        )
    await repo.revoke_session(target_session_id, iso(utcnow()))


async def change_password(
    repo: AuthRepository,
    user_id: str,
    current_session_id: str,
    current_password: object,
    new_password: object,
    settings: Settings | None = None,
) -> None:
    user = await repo.get_user_by_id(user_id)
    if user is None:
        raise AppError(401, "SESSION_EXPIRED", "Your session has ended. Sign in again.")
    if not isinstance(current_password, str) or not await _verify_password(
        user.password_hash, current_password
    ):
        raise AppError(401, "INVALID_CREDENTIALS", "The current password is incorrect.")
    checked = checked_password(new_password)
    await ensure_password_not_breached(checked, settings or get_settings())
    # One repository call so the hash update and the revocation commit or roll back
    # together. Keep this session active; every other device must sign in again.
    await repo.change_password_and_revoke_others(
        user_id,
        await _hash_password(checked),
        current_session_id,
        iso(utcnow()),
    )


async def delete_account(
    repo: AuthRepository,
    document_repo,
    user_id: str,
    password: object,
) -> None:
    user = await repo.get_user_by_id(user_id)
    if user is None:
        raise AppError(401, "SESSION_EXPIRED", "Your session has ended. Sign in again.")
    if not isinstance(password, str) or not await _verify_password(
        user.password_hash, password
    ):
        raise AppError(401, "INVALID_CREDENTIALS", "The password is incorrect.")
    # One repository call: PostgreSQL locks the user row, counts and deletes in one
    # transaction, so a concurrent upload cannot slip in between the count and delete.
    remaining = await repo.delete_user_if_no_documents(
        user_id, document_repo.count_for_user
    )
    if remaining:
        raise AppError(
            409,
            "DOCUMENTS_PRESENT",
            f"You still have {remaining} document(s). Delete them before deleting your account.",
        )
    # The database cascade removes sessions, refresh tokens and email tokens.
    audit_event("account_delete", "success", actor_id=user_id)


# --------------------------------------------------------------------------- TOTP MFA (Task 14)
def _invalid_mfa_code() -> AppError:
    return AppError(401, "INVALID_MFA_CODE", "That two-factor code is invalid or has expired.")


async def mfa_status(repo: AuthRepository, user_id: str) -> bool:
    record = await repo.get_mfa(user_id)
    return bool(record is not None and record.enabled_at is not None)


async def mfa_status_detail(repo: AuthRepository, user_id: str) -> tuple[bool, int]:
    """(enabled, unused recovery-code count) for the account panel."""
    record = await repo.get_mfa(user_id)
    enabled = bool(record is not None and record.enabled_at is not None)
    remaining = await repo.count_mfa_recovery_codes(user_id) if enabled else 0
    return enabled, remaining


def _check_mfa_attempts(
    event: str,
    user: UserRecord,
    backoff: LoginBackoff | None,
    attempt_limiter: RateLimiter | None,
) -> None:
    """Per-user second-factor attempt gates. Raises 429 when an attempt is refused."""
    if attempt_limiter is not None:
        try:
            attempt_limiter.check(f"user:{user.id}")
        except AppError:
            audit_event(event, "blocked", actor_id=user.id, reason="rate_limited")
            raise
    if backoff is not None:
        try:
            backoff.check(user.email)
        except AppError:
            audit_event(event, "blocked", actor_id=user.id, reason="login_backoff")
            raise


def _record_mfa_failure(
    event: str,
    user: UserRecord,
    backoff: LoginBackoff | None,
    reason: str,
) -> None:
    audit_event(event, "failure", actor_id=user.id, reason=reason)
    if backoff is not None:
        backoff.record_failure(user.email)


async def enroll_mfa(
    repo: AuthRepository, settings: Settings, user: UserRecord
) -> tuple[str, str]:
    """Start (or restart, while unconfirmed) enrolment. Returns (secret, otpauth_uri).

    The plaintext secret leaves the server only in this response, to the already
    authenticated owner; at rest it is AES-GCM ciphertext (see app.auth.totp).
    """
    existing = await repo.get_mfa(user.id)
    if existing is not None and existing.enabled_at is not None:
        audit_event("mfa_enroll", "failure", actor_id=user.id, reason="already_enabled")
        raise AppError(409, "MFA_ALREADY_ENABLED", "Two-factor authentication is already enabled.")
    secret = totp.generate_secret()
    now = iso(utcnow())
    await repo.upsert_mfa(
        MfaRecord(
            user_id=user.id,
            secret_encrypted=totp.encrypt_secret(secret, settings),
            created_at=now,
            updated_at=now,
        )
    )
    audit_event("mfa_enroll", "success", actor_id=user.id)
    return secret, totp.provisioning_uri(secret, user.email)


async def confirm_mfa(
    repo: AuthRepository, settings: Settings, user_id: str, code: object
) -> list[str]:
    """Confirm enrolment and mint the one-time recovery-code set.

    Returns the plaintext codes: this is the only moment they exist outside
    the owner's hands. Only their hashes are stored.
    """
    record = await repo.get_mfa(user_id)
    if record is None or record.enabled_at is not None:
        audit_event("mfa_confirm", "failure", actor_id=user_id, reason="not_enrolling")
        raise AppError(409, "MFA_NOT_ENROLLING", "Start two-factor enrolment first.")
    step = totp.verify_totp(totp.decrypt_secret(record.secret_encrypted, settings), code)
    if step is None or not await repo.enable_mfa(user_id, iso(utcnow()), step):
        audit_event("mfa_confirm", "failure", actor_id=user_id, reason="invalid_code")
        raise _invalid_mfa_code()
    codes = recovery.generate_recovery_codes()
    await repo.replace_mfa_recovery_codes(
        user_id, recovery.hash_recovery_codes(codes, settings), iso(utcnow())
    )
    audit_event("mfa_confirm", "success", actor_id=user_id)
    audit_event("mfa_recovery_codes_generated", "success", actor_id=user_id)
    return codes


async def disable_mfa(
    repo: AuthRepository,
    settings: Settings,
    user_id: str,
    password: object,
    code: object,
) -> None:
    """Disabling MFA needs the account password AND a current TOTP code."""
    user = await repo.get_user_by_id(user_id)
    if user is None:
        raise AppError(401, "SESSION_EXPIRED", "Your session has ended. Sign in again.")
    record = await repo.get_mfa(user_id)
    if record is None or record.enabled_at is None:
        audit_event("mfa_disable", "failure", actor_id=user_id, reason="mfa_not_enabled")
        raise AppError(409, "MFA_NOT_ENABLED", "Two-factor authentication is not enabled.")
    if not isinstance(password, str) or not await _verify_password(user.password_hash, password):
        audit_event("mfa_disable", "failure", actor_id=user_id, reason="invalid_credentials")
        raise AppError(401, "INVALID_CREDENTIALS", "The password is incorrect.")
    step = totp.verify_totp(totp.decrypt_secret(record.secret_encrypted, settings), code)
    if step is None or not await repo.consume_mfa_step(user_id, step):
        audit_event("mfa_disable", "failure", actor_id=user_id, reason="invalid_code")
        raise _invalid_mfa_code()
    await repo.delete_mfa(user_id)
    audit_event("mfa_disable", "success", actor_id=user_id)


async def complete_mfa_login(
    repo: AuthRepository,
    settings: Settings,
    challenge_token: object,
    code: object,
    backoff: LoginBackoff | None = None,
    attempt_limiter: RateLimiter | None = None,
) -> IssuedTokens:
    """Second factor: trade a valid password challenge + TOTP code for a real session."""
    if not isinstance(challenge_token, str) or not challenge_token:
        audit_event("mfa_login", "failure", reason="invalid_challenge")
        raise AppError(401, "INVALID_MFA_CHALLENGE", "This sign-in attempt has expired. Sign in again.")
    user_id = tokens.decode_mfa_challenge_token(challenge_token, settings)
    if user_id is None:
        audit_event("mfa_login", "failure", reason="invalid_challenge")
        raise AppError(401, "INVALID_MFA_CHALLENGE", "This sign-in attempt has expired. Sign in again.")
    user = await repo.get_user_by_id(user_id)
    record = await repo.get_mfa(user_id)
    if user is None or record is None or record.enabled_at is None or not user.email_verified_at:
        audit_event("mfa_login", "failure", actor_id=user_id, reason="mfa_not_enabled")
        raise _invalid_mfa_code()
    _check_mfa_attempts("mfa_login", user, backoff, attempt_limiter)
    step = totp.verify_totp(totp.decrypt_secret(record.secret_encrypted, settings), code)
    if step is None or not await repo.consume_mfa_step(user_id, step):
        _record_mfa_failure("mfa_login", user, backoff, "invalid_code")
        raise _invalid_mfa_code()
    if backoff is not None:
        backoff.record_success(user.email)
    issued = await _issue_session(repo, user, settings)
    audit_event("mfa_login", "success", actor_id=user_id, session_id=issued.session_id)
    return issued


_RECOVERY_FAILURE_REASONS = {
    "invalid": "invalid_code",
    "already_used": "code_already_used",
    "mfa_not_enabled": "mfa_not_enabled",
}


async def complete_mfa_recovery_login(
    repo: AuthRepository,
    settings: Settings,
    challenge_token: object,
    recovery_code: object,
    backoff: LoginBackoff | None = None,
    attempt_limiter: RateLimiter | None = None,
) -> IssuedTokens:
    """Recovery-code sign-in: spend a code, which atomically disables MFA,
    deletes the remaining codes and revokes every existing session. The new
    session is issued only after that transaction succeeds; the user must
    re-enrol MFA afterwards. Every failure returns the same generic error.
    """
    if not isinstance(challenge_token, str) or not challenge_token:
        audit_event("mfa_recovery_login", "failure", reason="invalid_challenge")
        raise AppError(401, "INVALID_MFA_CHALLENGE", "This sign-in attempt has expired. Sign in again.")
    user_id = tokens.decode_mfa_challenge_token(challenge_token, settings)
    if user_id is None:
        audit_event("mfa_recovery_login", "failure", reason="invalid_challenge")
        raise AppError(401, "INVALID_MFA_CHALLENGE", "This sign-in attempt has expired. Sign in again.")
    user = await repo.get_user_by_id(user_id)
    record = await repo.get_mfa(user_id)
    if user is None or record is None or record.enabled_at is None or not user.email_verified_at:
        audit_event("mfa_recovery_login", "failure", actor_id=user_id, reason="mfa_not_enabled")
        raise _invalid_mfa_code()
    _check_mfa_attempts("mfa_recovery_login", user, backoff, attempt_limiter)
    normalized = recovery.normalize_recovery_code(recovery_code)
    if normalized is None:
        _record_mfa_failure("mfa_recovery_login", user, backoff, "invalid_code")
        raise _invalid_mfa_code()
    code_hash = recovery.hash_recovery_code(normalized, settings)
    status = await repo.consume_mfa_recovery_code(user_id, code_hash, iso(utcnow()))
    if status != "ok":
        reason = _RECOVERY_FAILURE_REASONS.get(status, "invalid_code")
        _record_mfa_failure("mfa_recovery_login", user, backoff, reason)
        raise _invalid_mfa_code()
    if backoff is not None:
        backoff.record_success(user.email)
    issued = await _issue_session(repo, user, settings)
    audit_event(
        "mfa_recovery_login",
        "success",
        actor_id=user_id,
        session_id=issued.session_id,
        reason="mfa_disabled",
    )
    return issued


async def regenerate_recovery_codes(
    repo: AuthRepository,
    settings: Settings,
    user_id: str,
    password: object,
    code: object,
) -> list[str]:
    """Replace the recovery-code set. Requires password + a fresh TOTP code,
    exactly like disabling MFA. Returns the new plaintext codes once."""
    event = "mfa_recovery_codes_regenerated"
    user = await repo.get_user_by_id(user_id)
    if user is None:
        raise AppError(401, "SESSION_EXPIRED", "Your session has ended. Sign in again.")
    record = await repo.get_mfa(user_id)
    if record is None or record.enabled_at is None:
        audit_event(event, "failure", actor_id=user_id, reason="mfa_not_enabled")
        raise AppError(409, "MFA_NOT_ENABLED", "Two-factor authentication is not enabled.")
    if not isinstance(password, str) or not await _verify_password(user.password_hash, password):
        audit_event(event, "failure", actor_id=user_id, reason="invalid_credentials")
        raise AppError(401, "INVALID_CREDENTIALS", "The password is incorrect.")
    step = totp.verify_totp(totp.decrypt_secret(record.secret_encrypted, settings), code)
    if step is None or not await repo.consume_mfa_step(user_id, step):
        audit_event(event, "failure", actor_id=user_id, reason="invalid_code")
        raise _invalid_mfa_code()
    codes = recovery.generate_recovery_codes()
    await repo.replace_mfa_recovery_codes(
        user_id, recovery.hash_recovery_codes(codes, settings), iso(utcnow())
    )
    audit_event(event, "success", actor_id=user_id)
    return codes
