"""Day 2 auth endpoints: signup, verification, login, refresh rotation and logout."""
from fastapi import APIRouter, Depends, Request, Response

from app.auth import service, tokens
from app.auth.deps import (
    check_auth_rate_limits,
    get_email_sender,
    get_repository,
    require_auth_context,
    require_csrf,
)
from app.auth.repository import UserRecord
from app.config import get_settings
from app.errors import AppError
from app.schemas import (
    AuthResponse,
    ChangePasswordRequest,
    DeleteAccountRequest,
    EmailRequest,
    LoginRequest,
    MeResponse,
    MessageResponse,
    MfaCodeRequest,
    MfaConfirmResponse,
    MfaDisableRequest,
    MfaEnrollResponse,
    MfaLoginResponse,
    MfaRecoveryLoginRequest,
    MfaRecoveryRegenerateRequest,
    MfaStatusResponse,
    MfaVerifyLoginRequest,
    ResetPasswordRequest,
    SessionListResponse,
    SignupRequest,
    SignupResponse,
    TokenRequest,
)
from app.security.audit import audit_event
from app.services.document_repo import get_document_repository

router = APIRouter(prefix="/auth", tags=["auth"])


def _user_out(user: UserRecord) -> dict:
    return {
        "id": user.id,
        "email": user.email,
        "email_verified": bool(user.email_verified_at),
    }


def _set_refresh_cookie(response: Response, raw_token: str) -> None:
    settings = get_settings()
    response.set_cookie(
        tokens.refresh_cookie_name(settings),
        raw_token,
        max_age=settings.refresh_token_ttl_days * 24 * 60 * 60,
        httponly=True,
        secure=settings.refresh_cookie_secure,
        samesite="lax",
        # Narrow path: the browser never sends this cookie to document endpoints.
        path=settings.refresh_cookie_path,
    )
    # Transition: remove the old unprefixed cookie with its original Path so a stale copy
    # cannot keep being sent alongside the new one.
    if settings.is_production:
        _delete_cookie(
            response,
            tokens.REFRESH_COOKIE,
            path=settings.refresh_cookie_path,
            secure=settings.refresh_cookie_secure,
        )


def _delete_cookie(response: Response, name: str, *, path: str, secure: bool) -> None:
    response.delete_cookie(
        name, path=path, secure=secure, samesite="lax"
    )


def _delete_refresh_cookie(response: Response) -> None:
    settings = get_settings()
    # Clear both names: the secure prefixed cookie and the legacy unprefixed cookie.
    for name in tokens.REFRESH_COOKIE_NAMES:
        _delete_cookie(
            response,
            name,
            path=settings.refresh_cookie_path,
            secure=settings.refresh_cookie_secure,
        )


def _delete_csrf_cookie(response: Response) -> None:
    settings = get_settings()
    # Clear both CSRF names on logout/account deletion. Both use Path=/; __Host- also
    # requires Secure (in production) and no Domain attribute, which delete_cookie omits.
    for name in tokens.CSRF_COOKIE_NAMES:
        _delete_cookie(
            response,
            name,
            path="/",
            secure=settings.refresh_cookie_secure,
        )


def _set_csrf_cookie(response: Response, value: str) -> None:
    settings = get_settings()
    response.set_cookie(
        tokens.csrf_cookie_name(settings),
        value,
        httponly=False,  # JavaScript must copy it into X-CSRF-Token
        secure=settings.refresh_cookie_secure,
        samesite="lax",
        path="/",  # __Host- requires Path=/ and no Domain attribute
    )
    # Transition: delete the legacy unprefixed CSRF cookie with its original Path.
    if settings.is_production:
        _delete_cookie(
            response,
            tokens.CSRF_COOKIE,
            path="/",
            secure=settings.refresh_cookie_secure,
        )


def _rate_key(request: Request, raw_email: object) -> str:
    try:
        return service.normalize_email(raw_email)
    except Exception:
        # An invalid email still gets counted; do not let it skip the limiter.
        return str(raw_email).strip().lower()[:256]


@router.get("/csrf", response_model=MessageResponse)
def csrf_cookie(response: Response) -> dict:
    token = tokens.new_csrf_token()
    _set_csrf_cookie(response, token)
    return {"message": "CSRF cookie set."}


@router.post("/signup", status_code=201, response_model=SignupResponse)
async def signup(
    request: Request,
    body: SignupRequest,
    _: None = Depends(require_csrf),
) -> dict:
    check_auth_rate_limits(request, _rate_key(request, body.email))
    result = await service.signup(
        await get_repository(request),
        get_email_sender(request),
        get_settings(),
        body.email,
        body.password,
    )
    audit_event(
        "signup",
        "success",
        actor_id=result.user.id if result.created and result.user else None,
    )
    # Deliberately identical for a new account, an existing account and a delivery failure:
    # the caller must not be able to tell whether the address is already registered.
    return {
        "message": (
            "If this email can be registered, a verification link will be sent. "
            "Verify your email before signing in."
        ),
        "verification_required": True,
    }


@router.post("/login", response_model=AuthResponse | MfaLoginResponse)
async def login(
    request: Request,
    response: Response,
    body: LoginRequest,
    _: None = Depends(require_csrf),
) -> dict:
    check_auth_rate_limits(request, _rate_key(request, body.email))
    issued = await service.login(
        await get_repository(request),
        get_settings(),
        body.email,
        body.password,
        backoff=getattr(request.app.state, "login_backoff", None),
    )
    if isinstance(issued, service.MfaChallenge):
        # Password correct, second factor pending: no session and no refresh cookie yet.
        return {
            "user": _user_out(issued.user),
            "mfa_required": True,
            "mfa_token": issued.challenge_token,
        }
    _set_refresh_cookie(response, issued.refresh_token)
    return {
        "user": _user_out(issued.user),
        "session_id": issued.session_id,
        "access_token": issued.access_token,
    }


@router.post("/mfa/verify-login", response_model=AuthResponse)
async def mfa_verify_login(
    request: Request,
    response: Response,
    body: MfaVerifyLoginRequest,
    _: None = Depends(require_csrf),
) -> dict:
    check_auth_rate_limits(request, email_limit=False)
    issued = await service.complete_mfa_login(
        await get_repository(request),
        get_settings(),
        body.mfa_token,
        body.code,
        backoff=getattr(request.app.state, "login_backoff", None),
        attempt_limiter=getattr(request.app.state, "mfa_attempt_limiter", None),
    )
    _set_refresh_cookie(response, issued.refresh_token)
    return {
        "user": _user_out(issued.user),
        "session_id": issued.session_id,
        "access_token": issued.access_token,
    }


@router.post("/mfa/recovery-login", response_model=AuthResponse)
async def mfa_recovery_login(
    request: Request,
    response: Response,
    body: MfaRecoveryLoginRequest,
    _: None = Depends(require_csrf),
) -> dict:
    check_auth_rate_limits(request, email_limit=False)
    issued = await service.complete_mfa_recovery_login(
        await get_repository(request),
        get_settings(),
        body.mfa_token,
        body.recovery_code,
        backoff=getattr(request.app.state, "login_backoff", None),
        attempt_limiter=getattr(request.app.state, "mfa_attempt_limiter", None),
    )
    _set_refresh_cookie(response, issued.refresh_token)
    return {
        "user": _user_out(issued.user),
        "session_id": issued.session_id,
        "access_token": issued.access_token,
        # Spending a recovery code disables MFA; the client must prompt re-enrolment.
        "mfa_reenrollment_required": True,
    }


@router.get("/mfa/status", response_model=MfaStatusResponse)
async def mfa_status(
    request: Request,
    context=Depends(require_auth_context),
) -> dict:
    enabled, remaining = await service.mfa_status_detail(
        await get_repository(request), context.user_id
    )
    return {"enabled": enabled, "recovery_codes_remaining": remaining}


@router.post("/mfa/enroll", response_model=MfaEnrollResponse)
async def mfa_enroll(
    request: Request,
    context=Depends(require_auth_context),
    _: None = Depends(require_csrf),
) -> dict:
    check_auth_rate_limits(request, email_limit=False)
    repository = await get_repository(request)
    user = await repository.get_user_by_id(context.user_id)
    if user is None:
        raise AppError(401, "SESSION_EXPIRED", "Your session has ended. Sign in again.")
    secret, uri = await service.enroll_mfa(repository, get_settings(), user)
    return {"secret": secret, "otpauth_uri": uri}


@router.post("/mfa/confirm", response_model=MfaConfirmResponse)
async def mfa_confirm(
    request: Request,
    body: MfaCodeRequest,
    context=Depends(require_auth_context),
    _: None = Depends(require_csrf),
) -> dict:
    check_auth_rate_limits(request, email_limit=False)
    codes = await service.confirm_mfa(
        await get_repository(request), get_settings(), context.user_id, body.code
    )
    return {"message": "Two-factor authentication enabled.", "recovery_codes": codes}


@router.post("/mfa/recovery-codes/regenerate", response_model=MfaConfirmResponse)
async def mfa_regenerate_recovery_codes(
    request: Request,
    body: MfaRecoveryRegenerateRequest,
    context=Depends(require_auth_context),
    _: None = Depends(require_csrf),
) -> dict:
    check_auth_rate_limits(request, email_limit=False)
    codes = await service.regenerate_recovery_codes(
        await get_repository(request),
        get_settings(),
        context.user_id,
        body.password,
        body.code,
    )
    return {"message": "Recovery codes regenerated.", "recovery_codes": codes}


@router.post("/mfa/disable", response_model=MessageResponse)
async def mfa_disable(
    request: Request,
    body: MfaDisableRequest,
    context=Depends(require_auth_context),
    _: None = Depends(require_csrf),
) -> dict:
    check_auth_rate_limits(request, email_limit=False)
    await service.disable_mfa(
        await get_repository(request), get_settings(), context.user_id, body.password, body.code
    )
    return {"message": "Two-factor authentication disabled."}


@router.post("/verify-email", response_model=MessageResponse)
async def verify_email(
    request: Request,
    body: TokenRequest,
    _: None = Depends(require_csrf),
) -> dict:
    check_auth_rate_limits(request, tokens.hash_token(str(body.token or "")))
    await service.verify_email(await get_repository(request), body.token)
    return {"message": "Email verified. You can now sign in."}


@router.post("/resend-verification", response_model=MessageResponse)
async def resend_verification(
    request: Request,
    body: EmailRequest,
    _: None = Depends(require_csrf),
) -> dict:
    email_key = _rate_key(request, body.email)
    check_auth_rate_limits(request, email_key)
    await service.resend_verification(
        await get_repository(request), get_email_sender(request), get_settings(), body.email
    )
    return {"message": "If that account needs verification, a new link has been prepared."}


@router.post("/request-password-reset", response_model=MessageResponse)
async def request_password_reset(
    request: Request,
    body: EmailRequest,
    _: None = Depends(require_csrf),
) -> dict:
    email_key = _rate_key(request, body.email)
    check_auth_rate_limits(request, email_key)
    await service.request_password_reset(
        await get_repository(request), get_email_sender(request), get_settings(), body.email
    )
    return {"message": "If that account exists, a reset link has been prepared."}


@router.post("/reset-password", response_model=MessageResponse)
async def reset_password(
    request: Request,
    body: ResetPasswordRequest,
    _: None = Depends(require_csrf),
) -> dict:
    check_auth_rate_limits(request, tokens.hash_token(str(body.token or "")))
    await service.reset_password(
        await get_repository(request), get_settings(), body.token, body.password
    )
    return {"message": "Password changed. Sign in again with your new password."}


@router.post("/refresh", response_model=AuthResponse)
async def refresh(
    request: Request,
    response: Response,
    _: None = Depends(require_csrf),
) -> dict:
    check_auth_rate_limits(request, email_limit=False)
    issued = await service.refresh(
        await get_repository(request),
        get_settings(),
        tokens.read_preferred_cookie(request.cookies, tokens.REFRESH_COOKIE_NAMES),
    )
    _set_refresh_cookie(response, issued.refresh_token)
    return {
        "user": _user_out(issued.user),
        "session_id": issued.session_id,
        "access_token": issued.access_token,
    }


@router.post("/logout", response_model=MessageResponse)
async def logout(
    request: Request,
    response: Response,
    _: None = Depends(require_csrf),
) -> dict:
    check_auth_rate_limits(request, email_limit=False)
    await service.logout(
        await get_repository(request),
        tokens.read_preferred_cookie(request.cookies, tokens.REFRESH_COOKIE_NAMES),
    )
    _delete_refresh_cookie(response)
    _delete_csrf_cookie(response)
    return {"message": "Signed out."}


@router.get("/me", response_model=MeResponse)
async def me(
    request: Request,
    context=Depends(require_auth_context),
) -> dict:
    repository = await get_repository(request)
    sessions = await repository.list_active_session_ids(context.user_id)
    user = await repository.get_user_by_id(context.user_id)
    if user is None:
        # The account was removed after the dependency resolved it: same answer as a
        # dead session, never a 500.
        raise AppError(401, "SESSION_EXPIRED", "Your session has ended. Sign in again.")
    return {
        "user": _user_out(user),
        "session_id": context.session_id,
        "active_sessions": len(sessions),
    }


# --------------------------------------------------------------------------- session/account management
@router.get("/sessions", response_model=SessionListResponse)
async def list_sessions(
    request: Request,
    context=Depends(require_auth_context),
) -> dict:
    repository = await get_repository(request)
    pairs = await service.list_sessions(repository, context.user_id, context.session_id)
    return {
        "sessions": [
            {
                "id": session.id,
                "created_at": session.created_at,
                "expires_at": session.expires_at,
                "current": current,
            }
            for session, current in pairs
        ]
    }


@router.post("/sessions/revoke-others", response_model=MessageResponse)
async def revoke_other_sessions(
    request: Request,
    context=Depends(require_auth_context),
    _: None = Depends(require_csrf),
) -> dict:
    check_auth_rate_limits(request, email_limit=False)
    repository = await get_repository(request)
    removed = await service.revoke_other_sessions(
        repository, context.user_id, context.session_id
    )
    audit_event(
        "session_revoke_others", "success",
        actor_id=context.user_id, session_id=context.session_id,
    )
    return {"message": f"Signed out {removed} other session(s)."}


@router.post("/sessions/{session_id}/revoke", response_model=MessageResponse)
async def revoke_session(
    session_id: str,
    request: Request,
    context=Depends(require_auth_context),
    _: None = Depends(require_csrf),
) -> dict:
    check_auth_rate_limits(request, email_limit=False)
    repository = await get_repository(request)
    await service.revoke_selected_session(
        repository, context.user_id, context.session_id, session_id
    )
    audit_event(
        "session_revoke", "success",
        actor_id=context.user_id, session_id=context.session_id, reason="selected",
    )
    return {"message": "Session signed out."}


@router.post("/change-password", response_model=MessageResponse)
async def change_password(
    request: Request,
    body: ChangePasswordRequest,
    context=Depends(require_auth_context),
    _: None = Depends(require_csrf),
) -> dict:
    check_auth_rate_limits(request, email_limit=False)
    await service.change_password(
        await get_repository(request),
        context.user_id,
        context.session_id,
        body.current_password,
        body.new_password,
        settings=get_settings(),
    )
    audit_event(
        "password_change", "success",
        actor_id=context.user_id, session_id=context.session_id,
    )
    return {"message": "Password changed. Other devices were signed out."}


@router.post("/account/delete", response_model=MessageResponse)
async def delete_account(
    request: Request,
    response: Response,
    body: DeleteAccountRequest,
    context=Depends(require_auth_context),
    _: None = Depends(require_csrf),
) -> dict:
    check_auth_rate_limits(request, email_limit=False)
    await service.delete_account(
        await get_repository(request),
        await get_document_repository(request),
        context.user_id,
        body.password,
    )
    _delete_refresh_cookie(response)
    _delete_csrf_cookie(response)
    return {"message": "Account deleted."}
