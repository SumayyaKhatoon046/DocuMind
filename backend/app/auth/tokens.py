"""Tokens and cookies used by the Day 2 auth flows.

Design rules:
  * Access tokens are short-lived HS256 JWTs sent in the Authorization header. Keeping them
    out of cookies means ordinary document requests are not vulnerable to CSRF.
  * Refresh tokens are long, random, opaque strings stored hashed in the database and sent
    ONLY in an HttpOnly cookie. They are rotated on every use, with reuse detection.
  * CSRF protection for the auth endpoints is a double-submit cookie: JavaScript must copy
    the readable cookie into X-CSRF-Token. SameSite=Lax is a second layer, not the only one.
"""
import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import jwt

from app.config import Settings
from app.errors import AppError

REFRESH_COOKIE = "documind_refresh"
CSRF_COOKIE = "documind_csrf"
CSRF_HEADER = "X-CSRF-Token"
JWT_ISSUER = "documind"
JWT_AUDIENCE = "documind-api"
PLACEHOLDER_PREFIX = "REPLACE_"
MIN_SECRET_LENGTH = 32


@dataclass(frozen=True)
class AccessClaims:
    user_id: str
    session_id: str


def new_uuid() -> str:
    return str(uuid.uuid4())


def new_opaque_token() -> str:
    """~384 bits of entropy. Never stored or logged in plain text."""
    return secrets.token_urlsafe(48)


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _signing_key(settings: Settings) -> str:
    secret = settings.jwt_secret.strip()
    if not secret or secret.startswith(PLACEHOLDER_PREFIX) or len(secret) < MIN_SECRET_LENGTH:
        raise AppError(
            503,
            "AUTH_SECRET_NOT_CONFIGURED",
            "The server is missing a valid JWT_SECRET. The administrator must set it (see README).",
        )
    return secret


def make_access_token(claims: AccessClaims, settings: Settings) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": claims.user_id,
        "sid": claims.session_id,
        "typ": "access",
        "iss": JWT_ISSUER,
        "aud": JWT_AUDIENCE,
        "iat": now,
        "nbf": now,
        "exp": now + timedelta(minutes=settings.access_token_ttl_minutes),
        "jti": secrets.token_urlsafe(16),
    }
    return jwt.encode(payload, _signing_key(settings), algorithm="HS256")


def decode_access_token(token: str, settings: Settings) -> AccessClaims | None:
    try:
        payload = jwt.decode(
            token,
            _signing_key(settings),
            algorithms=["HS256"],
            issuer=JWT_ISSUER,
            audience=JWT_AUDIENCE,
            options={"require": ["sub", "sid", "typ", "exp", "iat", "nbf"]},
        )
        if payload.get("typ") != "access":
            return None
        user_id, session_id = payload["sub"], payload["sid"]
        # Both IDs become database lookups and, indirectly, storage namespaces. Reject
        # anything that is not a canonical UUID before it can reach either.
        if str(uuid.UUID(user_id)) != user_id or str(uuid.UUID(session_id)) != session_id:
            return None
        return AccessClaims(user_id=user_id, session_id=session_id)
    except AppError:
        raise  # a missing server secret is a 503 configuration problem, not a bad token
    except (jwt.PyJWTError, ValueError, TypeError, KeyError):
        return None


def csrf_matches(cookie_value: str | None, header_value: str | None) -> bool:
    if not cookie_value or not header_value:
        return False
    return hmac.compare_digest(cookie_value, header_value)
