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
from app.schemas import (
    AuthResponse,
    EmailRequest,
    LoginRequest,
    MeResponse,
    MessageResponse,
    ResetPasswordRequest,
    SignupRequest,
    SignupResponse,
    TokenRequest,
)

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
        tokens.REFRESH_COOKIE,
        raw_token,
        max_age=settings.refresh_token_ttl_days * 24 * 60 * 60,
        httponly=True,
        secure=settings.refresh_cookie_secure,
        samesite="lax",
        # Narrow path: the browser never sends this cookie to document endpoints.
        path=settings.refresh_cookie_path,
    )


def _delete_refresh_cookie(response: Response) -> None:
    settings = get_settings()
    response.delete_cookie(
        tokens.REFRESH_COOKIE,
        path=settings.refresh_cookie_path,
        secure=settings.refresh_cookie_secure,
        samesite="lax",
    )


def _set_csrf_cookie(response: Response, value: str) -> None:
    settings = get_settings()
    response.set_cookie(
        tokens.CSRF_COOKIE,
        value,
        httponly=False,  # JavaScript must copy it into X-CSRF-Token
        secure=settings.refresh_cookie_secure,
        samesite="lax",
        path="/",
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
    response: Response,
    body: SignupRequest,
    _: None = Depends(require_csrf),
) -> dict:
    check_auth_rate_limits(request, _rate_key(request, body.email))
    settings = get_settings()
    result = await service.signup(
        await get_repository(request), get_email_sender(request), settings, body.email, body.password
    )
    _set_refresh_cookie(response, result.refresh_token)
    return {
        "user": _user_out(result.user),
        "session_id": result.session_id,
        "access_token": result.access_token,
        "email_sent": result.email_sent,
        "email_delivery_blocked": result.email_delivery_blocked,
        "verification_token": result.verification_token,
    }


@router.post("/login", response_model=AuthResponse)
async def login(
    request: Request,
    response: Response,
    body: LoginRequest,
    _: None = Depends(require_csrf),
) -> dict:
    check_auth_rate_limits(request, _rate_key(request, body.email))
    issued = await service.login(
        await get_repository(request), get_settings(), body.email, body.password
    )
    _set_refresh_cookie(response, issued.refresh_token)
    return {
        "user": _user_out(issued.user),
        "session_id": issued.session_id,
        "access_token": issued.access_token,
    }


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
        await get_repository(request), get_settings(), request.cookies.get(tokens.REFRESH_COOKIE)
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
    await service.logout(await get_repository(request), request.cookies.get(tokens.REFRESH_COOKIE))
    _delete_refresh_cookie(response)
    return {"message": "Signed out."}


@router.get("/me", response_model=MeResponse)
async def me(
    request: Request,
    context=Depends(require_auth_context),
) -> dict:
    repository = await get_repository(request)
    sessions = await repository.list_active_session_ids(context.user_id)
    user = await repository.get_user_by_id(context.user_id)
    return {
        "user": _user_out(user),  # type: ignore[arg-type]
        "session_id": context.session_id,
        "active_sessions": len(sessions),
    }
