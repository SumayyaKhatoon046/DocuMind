"""Day 2 auth verification. Everything runs locally with fake email and in-memory storage.

No PostgreSQL/Neon or email credentials are available in this environment, so these tests do
NOT claim real delivery or a real database connection. The PostgreSQL adapter is exercised
only by code review/static checks; external integration remains explicitly blocked.
"""
import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import jwt
import pytest

from app.auth import service, tokens
from app.auth.deps import check_auth_rate_limits
from app.auth.repository import (
    MemoryAuthRepository,
    RefreshRecord,
    SessionRecord,
    UserRecord,
    iso,
    utcnow,
)
from app.config import get_settings
from app.errors import AppError
from app.security.rate_limit import RateLimiter

JWT_SECRET = "jwt-test-secret-" + "j" * 48
PASSWORD = "CorrectHorseBatteryStaple42"


class FakeEmailSender:
    """Captures links instead of contacting an external provider."""

    def __init__(self):
        self.verification_tokens = []
        self.reset_tokens = []

    @staticmethod
    def _token(link):
        return parse_qs(urlsplit(link).query)["token"][0]

    def send_verification(self, email, token, settings):
        self.verification_tokens.append((email, token))
        return True

    def send_password_reset(self, email, token, settings):
        self.reset_tokens.append((email, token))
        return True


class FailingEmailSender(FakeEmailSender):
    """A configured provider that refuses the message: must not be reported as delivered."""

    def send_verification(self, email, token, settings):
        return False

    def send_password_reset(self, email, token, settings):
        return False


@pytest.fixture
def auth_api(make_api):
    """Test client with a real JWT secret and an injectable fake email provider."""

    def _make(**env):
        defaults = {"JWT_SECRET": JWT_SECRET}
        defaults.update({k.upper(): str(v) for k, v in env.items()})
        client = make_api(**defaults)
        client.app.state.email_sender = FakeEmailSender()
        return client

    return _make


def sender(client) -> FakeEmailSender:
    return client.app.state.email_sender


def use_refresh(client, token):
    """Replace only the refresh cookie, keeping the CSRF cookie intact."""
    client.cookies.pop("documind_refresh", None)
    client.cookies.set("documind_refresh", token, path="/auth")


def auth_post(client, path, **body):
    token = client.cookies.get("documind_csrf")
    headers = {"X-CSRF-Token": token} if token else {}
    return client.post(path, headers=headers, json=body)


def session_post(client, path, session_id, **body):
    """Like auth_post, but sends an explicit X-Session-ID for the per-client limiter."""
    token = client.cookies.get("documind_csrf")
    headers = {"X-CSRF-Token": token} if token else {}
    headers["X-Session-ID"] = session_id
    return client.post(path, headers=headers, json=body)


def bootstrap(client, email, password=PASSWORD):
    """Sign up, verify, and sign in. Returns the login response body."""
    if not client.cookies.get("documind_csrf"):
        client.get("/auth/csrf")
    r = auth_post(client, "/auth/signup", email=email, password=password)
    assert r.status_code == 201, r.text
    # The token is delivered by email, never by the neutral HTTP response.
    verification_token = sender(client).verification_tokens[-1][1]
    r = auth_post(client, "/auth/verify-email", token=verification_token)
    assert r.status_code == 200, r.text
    r = auth_post(client, "/auth/login", email=email, password=password)
    assert r.status_code == 200, r.text
    return r.json()


# --------------------------------------------------------------------------- CSRF / signup
def test_csrf_cookie_is_set_and_state_changes_require_the_header(auth_api):
    client = auth_api()
    r = client.post("/auth/signup", json={"email": "a@example.com", "password": PASSWORD})
    assert r.status_code == 403 and r.json()["error"]["code"] == "CSRF_FAILED"

    csrf = client.get("/auth/csrf")
    assert csrf.status_code == 200 and client.cookies.get("documind_csrf")

    wrong = client.post(
        "/auth/signup",
        headers={"X-CSRF-Token": "not-the-cookie"},
        json={"email": "a@example.com", "password": PASSWORD},
    )
    assert wrong.status_code == 403 and wrong.json()["error"]["code"] == "CSRF_FAILED"


@pytest.mark.parametrize(
    "path,body",
    [
        ("/auth/signup", {"email": "csrf@example.com", "password": PASSWORD}),
        ("/auth/login", {"email": "csrf@example.com", "password": PASSWORD}),
        ("/auth/verify-email", {"token": "x"}),
        ("/auth/resend-verification", {"email": "csrf@example.com"}),
        ("/auth/request-password-reset", {"email": "csrf@example.com"}),
        ("/auth/reset-password", {"token": "x", "password": PASSWORD}),
        ("/auth/refresh", {}),
        ("/auth/logout", {}),
    ],
)
def test_every_state_changing_auth_route_requires_csrf(auth_api, path, body):
    client = auth_api()  # no GET /auth/csrf first
    r = client.post(path, json=body)
    assert r.status_code == 403 and r.json()["error"]["code"] == "CSRF_FAILED"


def test_signup_creates_an_unverified_account_without_issuing_a_session(make_api):
    client = make_api(JWT_SECRET=JWT_SECRET)  # deliberately no injected email sender
    client.get("/auth/csrf")
    r = auth_post(client, "/auth/signup", email="User@Example.COM", password=PASSWORD)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body == {
        "message": (
            "If this email can be registered, a verification link will be sent. "
            "Verify your email before signing in."
        ),
        "verification_required": True,
    }
    # No authenticated session is handed to an unverified account.
    assert "access_token" not in body and "session_id" not in body
    assert r.cookies.get("documind_refresh") is None
    assert not [h for h in r.headers.get_list("set-cookie") if "documind_refresh=" in h.lower()]

    # Secrets are one-way hashes at rest, not the raw values the browser/provider saw.
    repo = client.app.state.auth_repository
    user = asyncio.run(repo.get_user_by_email("user@example.com"))
    assert user.email_verified_at is None
    assert user.password_hash.startswith("$argon2id$")
    assert user.password_hash != PASSWORD
    assert asyncio.run(repo.list_active_session_ids(user.id)) == []


def test_signup_uses_the_injected_provider_without_claiming_delivery_itself(auth_api):
    client = auth_api()
    fake = sender(client)
    client.get("/auth/csrf")
    r = auth_post(client, "/auth/signup", email="mail@example.com", password=PASSWORD)
    assert r.status_code == 201
    assert r.json()["verification_required"] is True
    assert fake.verification_tokens and fake.verification_tokens[0][0] == "mail@example.com"


def test_configured_provider_failure_does_not_leak_account_existence(auth_api):
    client = auth_api(
        EMAIL_PROVIDER="resend",
        RESEND_API_KEY="re_test_key_not_real",
        EMAIL_FROM="DocuMind <noreply@example.com>",
    )
    client.app.state.email_sender = FailingEmailSender()
    client.get("/auth/csrf")

    failed = auth_post(client, "/auth/signup", email="failed-mail@example.com", password=PASSWORD)
    assert failed.status_code == 201
    body = failed.json()
    assert body["verification_required"] is True
    assert "access_token" not in body and "session_id" not in body
    assert failed.cookies.get("documind_refresh") is None


def test_weak_password_and_bad_email_are_rejected(auth_api):
    client = auth_api()
    client.get("/auth/csrf")
    r = auth_post(client, "/auth/signup", email="bad@example.com", password="short")
    assert r.status_code == 400 and r.json()["error"]["code"] == "WEAK_PASSWORD"
    r = auth_post(client, "/auth/signup", email="not-an-email", password=PASSWORD)
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_EMAIL"


def test_duplicate_signup_is_neutral_and_does_not_resend(auth_api):
    client = auth_api()
    fake = sender(client)
    client.get("/auth/csrf")
    first = auth_post(client, "/auth/signup", email="dup@example.com", password=PASSWORD)
    assert first.status_code == 201
    duplicate = auth_post(client, "/auth/signup", email="dup@example.com", password=PASSWORD)
    assert duplicate.status_code == 201
    assert duplicate.json() == first.json()
    assert duplicate.json()["verification_required"] is True
    assert "email_already_registered" not in duplicate.text.lower()
    # Only the original account creation sent an email; the duplicate did nothing.
    assert len(fake.verification_tokens) == 1


# --------------------------------------------------------------------------- verification
def test_login_requires_verification_and_token_is_single_use(auth_api):
    client = auth_api()
    client.get("/auth/csrf")
    signup = auth_post(client, "/auth/signup", email="verify@example.com", password=PASSWORD)
    token = sender(client).verification_tokens[-1][1]

    denied = auth_post(client, "/auth/login", email="verify@example.com", password=PASSWORD)
    assert denied.status_code == 403 and denied.json()["error"]["code"] == "EMAIL_NOT_VERIFIED"

    ok = auth_post(client, "/auth/verify-email", token=token)
    assert ok.status_code == 200
    reused = auth_post(client, "/auth/verify-email", token=token)
    assert reused.status_code == 400 and reused.json()["error"]["code"] == "INVALID_VERIFICATION_TOKEN"
    assert auth_post(client, "/auth/login", email="verify@example.com", password=PASSWORD).status_code == 200


def test_wrong_password_and_unknown_email_have_the_same_error(auth_api):
    client = auth_api()
    bootstrap(client, "known@example.com")
    wrong = auth_post(client, "/auth/login", email="known@example.com", password="WrongPassword123!")
    unknown = auth_post(client, "/auth/login", email="nobody@example.com", password=PASSWORD)
    for r in (wrong, unknown):
        assert r.status_code == 401 and r.json()["error"]["code"] == "INVALID_CREDENTIALS"
        assert r.json()["error"]["message"] == "Invalid email or password."


# --------------------------------------------------------------------------- refresh/session
def test_refresh_rotates_the_cookie_and_immediate_replay_gets_grace(auth_api):
    client = auth_api()
    session = bootstrap(client, "rotate@example.com")
    old_refresh = client.cookies.get("documind_refresh")
    assert old_refresh

    rotated = auth_post(client, "/auth/refresh")
    assert rotated.status_code == 200, rotated.text
    new_refresh = client.cookies.get("documind_refresh")
    assert new_refresh and new_refresh != old_refresh
    assert rotated.json()["session_id"] == session["session_id"]

    # Replay inside the 10 s grace: distinct error, NO mass revocation.
    use_refresh(client, old_refresh)
    replay = auth_post(client, "/auth/refresh")
    assert replay.status_code == 401
    assert replay.json()["error"]["code"] == "REFRESH_TOKEN_ALREADY_ROTATED"

    # The still-unexpired successor keeps working; grace did not revoke the family.
    use_refresh(client, new_refresh)
    assert auth_post(client, "/auth/refresh").status_code == 200


def test_refresh_reuse_outside_grace_revokes_the_family(auth_api):
    client = auth_api(REFRESH_ROTATION_GRACE_SECONDS="0")
    bootstrap(client, "reuse@example.com")
    old_refresh = client.cookies.get("documind_refresh")

    rotated = auth_post(client, "/auth/refresh")
    assert rotated.status_code == 200, rotated.text
    new_refresh = client.cookies.get("documind_refresh")

    use_refresh(client, old_refresh)
    reuse = auth_post(client, "/auth/refresh")
    assert reuse.status_code == 401 and reuse.json()["error"]["code"] == "SESSION_REUSE_DETECTED"

    use_refresh(client, new_refresh)
    dead = auth_post(client, "/auth/refresh")
    # The replay revoked every token in the family, including this still-unexpired one.
    assert dead.status_code == 401 and dead.json()["error"]["code"] == "SESSION_REUSE_DETECTED"


def test_refresh_can_rotate_repeatedly_with_the_correct_owner_and_session(auth_api):
    client = auth_api()
    session = bootstrap(client, "twice@example.com")
    first = client.cookies.get("documind_refresh")

    second_response = auth_post(client, "/auth/refresh")
    assert second_response.status_code == 200, second_response.text
    second = client.cookies.get("documind_refresh")
    assert second != first

    third_response = auth_post(client, "/auth/refresh")
    assert third_response.status_code == 200, third_response.text  # the bug: this used to be invalid
    third = client.cookies.get("documind_refresh")
    assert third != second
    assert third_response.json()["session_id"] == session["session_id"]

    record = client.app.state.auth_repository._refresh[tokens.hash_token(third)]
    assert record.user_id == session["user"]["id"]
    assert record.session_id == session["session_id"]


def test_expired_refresh_token_is_rejected(make_api):
    make_api(JWT_SECRET=JWT_SECRET)
    settings = get_settings()
    now = utcnow()
    repo = MemoryAuthRepository()
    user = UserRecord(
        id=str(uuid4()),
        email="expired-refresh@example.com",
        password_hash="not-used",
        email_verified_at=iso(now),
        created_at=iso(now),
    )
    session = SessionRecord(
        id=str(uuid4()),
        user_id=user.id,
        created_at=iso(now),
        expires_at=iso(now + timedelta(days=1)),
    )
    raw = tokens.new_opaque_token()
    expired_record = RefreshRecord(
        token_hash=tokens.hash_token(raw),
        user_id=user.id,
        session_id=session.id,
        family_id=tokens.new_uuid(),
        expires_at=iso(now - timedelta(seconds=1)),
        created_at=iso(now - timedelta(days=2)),
    )

    async def prepare():
        await repo.create_user(user)
        await repo.create_session(session)
        await repo.create_refresh_token(expired_record)

    asyncio.run(prepare())
    with pytest.raises(AppError) as exc:
        asyncio.run(service.refresh(repo, settings, raw))
    assert exc.value.code == "REFRESH_TOKEN_EXPIRED"


def test_unverified_refresh_does_not_rotate_or_revoke_sessions(auth_api):
    """Defense in depth for any pre-existing unverified session.

    Signup no longer creates a session, so this seeds one directly to keep the repository
    contract covered: rotation is refused and nothing is revoked or rotated.
    """
    client = auth_api()
    client.get("/auth/csrf")
    auth_post(client, "/auth/signup", email="pending@example.com", password=PASSWORD)
    repo = client.app.state.auth_repository
    user = asyncio.run(repo.get_user_by_email("pending@example.com"))
    assert user.email_verified_at is None

    now = utcnow()
    other_session = SessionRecord(
        id=str(uuid4()),
        user_id=user.id,
        created_at=iso(now),
        expires_at=iso(now + timedelta(days=1)),
    )
    other_raw = tokens.new_opaque_token()
    asyncio.run(repo.create_session(other_session))
    asyncio.run(
        repo.create_refresh_token(
            RefreshRecord(
                token_hash=tokens.hash_token(other_raw),
                user_id=user.id,
                session_id=other_session.id,
                family_id=tokens.new_uuid(),
                expires_at=iso(now + timedelta(days=30)),
                created_at=iso(now),
            )
        )
    )

    for _ in range(3):
        with pytest.raises(AppError) as exc:
            asyncio.run(service.refresh(repo, get_settings(), other_raw))
        assert exc.value.status_code == 403 and exc.value.code == "EMAIL_NOT_VERIFIED"

    # The presented token was never rotated or revoked...
    assert asyncio.run(repo.get_session(other_session.id)) is not None
    assert repo._refresh[tokens.hash_token(other_raw)].revoked_at is None

    # After verification the original token still works and refreshes normally.
    token = sender(client).verification_tokens[-1][1]
    verified = auth_post(client, "/auth/verify-email", token=token)
    assert verified.status_code == 200
    issued = asyncio.run(service.refresh(repo, get_settings(), other_raw))
    assert issued.session_id == other_session.id
    assert (
        asyncio.run(repo.revoke_refresh_token(tokens.hash_token(issued.refresh_token), iso(utcnow())))
        == other_session.id
    )


def test_refresh_without_cookie_or_csrf_is_rejected(auth_api):
    client = auth_api()
    client.get("/auth/csrf")
    missing = auth_post(client, "/auth/refresh")
    assert missing.status_code == 401 and missing.json()["error"]["code"] == "REFRESH_TOKEN_REQUIRED"
    session = bootstrap(client, "nocookie@example.com")
    assert session["access_token"]


def test_logout_revokes_the_refresh_token(auth_api):
    client = auth_api()
    bootstrap(client, "logout@example.com")
    token = client.cookies.get("documind_refresh")
    r = auth_post(client, "/auth/logout")
    assert r.status_code == 200
    # Logout clears the CSRF cookie too; obtain a fresh one before the replay request.
    client.get("/auth/csrf")
    use_refresh(client, token)
    again = auth_post(client, "/auth/refresh")
    # A revoked token presented again is treated as reuse: every session stays revoked.
    assert again.status_code == 401 and again.json()["error"]["code"] == "SESSION_REUSE_DETECTED"


# --------------------------------------------------------------------------- reset/me
def test_password_reset_changes_password_and_kills_sessions(auth_api):
    client = auth_api()
    session = bootstrap(client, "reset@example.com")
    fake = sender(client)
    client.get("/auth/csrf")
    r = auth_post(client, "/auth/request-password-reset", email="reset@example.com")
    assert r.status_code == 200
    assert fake.reset_tokens and fake.reset_tokens[-1][0] == "reset@example.com"
    reset_token = fake.reset_tokens[-1][1]

    changed = auth_post(client, "/auth/reset-password", token=reset_token, password="NewPassword12345!")
    assert changed.status_code == 200
    reused = auth_post(client, "/auth/reset-password", token=reset_token, password="AnotherPassword12!")
    assert reused.status_code == 400 and reused.json()["error"]["code"] == "INVALID_RESET_TOKEN"

    denied = auth_post(client, "/auth/login", email="reset@example.com", password=PASSWORD)
    assert denied.status_code == 401
    assert auth_post(
        client, "/auth/login", email="reset@example.com", password="NewPassword12345!"
    ).status_code == 200

    # The old access token no longer works even though it has not expired.
    headers = {"Authorization": f"Bearer {session['access_token']}", "X-Session-ID": session["session_id"]}
    me = client.get("/auth/me", headers=headers)
    assert me.status_code == 401 and me.json()["error"]["code"] == "SESSION_EXPIRED"


def test_me_requires_a_bearer_token(auth_api):
    client = auth_api()
    r = client.get("/auth/me")
    assert r.status_code == 401 and r.json()["error"]["code"] == "AUTH_REQUIRED"
    session = bootstrap(client, "me@example.com")
    r = client.get(
        "/auth/me",
        headers={
            "Authorization": f"Bearer {session['access_token']}",
            "X-Session-ID": session["session_id"],
        },
    )
    assert r.status_code == 200 and r.json()["user"]["email"] == "me@example.com"
    assert r.json()["active_sessions"] >= 1


def test_tampered_access_token_is_rejected(auth_api):
    client = auth_api()
    session = bootstrap(client, "token@example.com")
    headers = {"Authorization": f"Bearer {session['access_token']}x", "X-Session-ID": session["session_id"]}
    r = client.get("/auth/me", headers=headers)
    assert r.status_code == 401 and r.json()["error"]["code"] == "INVALID_ACCESS_TOKEN"


def test_expired_access_token_is_rejected(auth_api):
    client = auth_api()
    now = utcnow()
    expired = jwt.encode(
        {
            "sub": str(uuid4()),
            "sid": str(uuid4()),
            "typ": "access",
            "iss": tokens.JWT_ISSUER,
            "aud": tokens.JWT_AUDIENCE,
            "iat": now - timedelta(minutes=10),
            "nbf": now - timedelta(minutes=10),
            "exp": now - timedelta(minutes=5),
            "jti": "expired-test",
        },
        JWT_SECRET,
        algorithm="HS256",
    )
    r = client.get("/auth/me", headers={"Authorization": f"Bearer {expired}"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "INVALID_ACCESS_TOKEN"


# --------------------------------------------------------------------------- rate limits
def test_auth_endpoints_are_rate_limited_per_email(auth_api):
    client = auth_api(AUTH_EMAIL_RATE_LIMIT_PER_MINUTE=2)
    client.get("/auth/csrf")
    assert auth_post(client, "/auth/signup", email="limited@example.com", password=PASSWORD).status_code == 201
    assert auth_post(client, "/auth/signup", email="limited@example.com", password=PASSWORD).status_code == 201
    r = auth_post(client, "/auth/signup", email="limited@example.com", password=PASSWORD)
    assert r.status_code == 429 and r.json()["error"]["code"] == "RATE_LIMITED"


def test_auth_endpoints_are_rate_limited_per_ip(auth_api):
    client = auth_api(AUTH_IP_RATE_LIMIT_PER_MINUTE=2, AUTH_EMAIL_RATE_LIMIT_PER_MINUTE=100)
    client.get("/auth/csrf")
    for number in range(2):
        r = auth_post(client, "/auth/signup", email=f"ip-{number}@example.com", password=PASSWORD)
        assert r.status_code == 201, r.text
    r = auth_post(client, "/auth/signup", email="ip-2@example.com", password=PASSWORD)
    assert r.status_code == 429 and r.json()["error"]["code"] == "RATE_LIMITED"


def test_auth_limit_is_per_session_not_shared_ip(auth_api):
    """Two users behind one proxy IP must not share one tiny bucket."""
    client = auth_api(
        AUTH_IP_RATE_LIMIT_PER_MINUTE=2,
        AUTH_EMAIL_RATE_LIMIT_PER_MINUTE=100,
        AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE=1000,
    )
    client.get("/auth/csrf")
    first, second = str(uuid4()), str(uuid4())
    for number in range(2):
        r = session_post(
            client, "/auth/signup", first, email=f"first-{number}@example.com", password=PASSWORD
        )
        assert r.status_code == 201, r.text
    r = session_post(client, "/auth/signup", first, email="first-2@example.com", password=PASSWORD)
    assert r.status_code == 429 and r.json()["error"]["code"] == "RATE_LIMITED"
    # A different session behind the same client IP still has its own bucket.
    r = session_post(client, "/auth/signup", second, email="second-0@example.com", password=PASSWORD)
    assert r.status_code == 201, r.text


def test_spoofed_forwarded_for_does_not_change_the_bucket(auth_api):
    client = auth_api(
        AUTH_IP_RATE_LIMIT_PER_MINUTE=2,
        AUTH_EMAIL_RATE_LIMIT_PER_MINUTE=100,
        AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE=1000,
    )
    client.get("/auth/csrf")
    token = client.cookies.get("documind_csrf")
    for number in range(2):
        r = client.post(
            "/auth/signup",
            headers={"X-CSRF-Token": token, "X-Forwarded-For": f"203.0.113.{number}"},
            json={"email": f"xff-{number}@example.com", "password": PASSWORD},
        )
        assert r.status_code == 201, r.text
    r = client.post(
        "/auth/signup",
        headers={"X-CSRF-Token": token, "X-Forwarded-For": "198.51.100.99"},
        json={"email": "xff-2@example.com", "password": PASSWORD},
    )
    assert r.status_code == 429 and r.json()["error"]["code"] == "RATE_LIMITED"


def test_global_auth_ceiling_is_shared_across_sessions_and_emails(auth_api):
    client = auth_api(
        AUTH_IP_RATE_LIMIT_PER_MINUTE=100,
        AUTH_EMAIL_RATE_LIMIT_PER_MINUTE=100,
        AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE=2,
    )
    client.get("/auth/csrf")
    for number in range(2):
        r = session_post(
            client, "/auth/signup", str(uuid4()), email=f"global-{number}@example.com", password=PASSWORD
        )
        assert r.status_code == 201, r.text
    r = session_post(client, "/auth/signup", str(uuid4()), email="global-2@example.com", password=PASSWORD)
    assert r.status_code == 429 and r.json()["error"]["code"] == "RATE_LIMITED"


def test_refresh_is_not_limited_by_a_shared_email_bucket(auth_api):
    """Refresh has no email, so it must not consume one shared 10/min bucket."""
    client = auth_api(
        AUTH_EMAIL_RATE_LIMIT_PER_MINUTE=2,
        AUTH_IP_RATE_LIMIT_PER_MINUTE=100,
        AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE=1000,
    )
    bootstrap(client, "refresh-bucket@example.com")
    # The old code used the constant key "refresh" with the email limiter, so the third
    # refresh across the whole application returned 429.
    for _ in range(3):
        r = auth_post(client, "/auth/refresh")
        assert r.status_code == 200, r.text


# ------------------------------------------------------- concurrency (atomic counters)
class _FakeClient:
    def __init__(self, host: str) -> None:
        self.host = host


class _FakeState:
    def __init__(self, **values) -> None:
        self.__dict__.update(values)


class _FakeApp:
    def __init__(self, state: _FakeState) -> None:
        self.state = state


class _FakeRequest:
    def __init__(self, state: _FakeState, session_id: str | None = None, ip: str = "203.0.113.7"):
        self.app = _FakeApp(state)
        self.headers = {"X-Session-ID": session_id} if session_id else {}
        self.client = _FakeClient(ip)


def _attempt(call, barrier):
    barrier.wait()
    try:
        call()
        return True
    except AppError:
        return False


def test_rate_limiter_is_atomic_under_concurrency():
    limiter = RateLimiter(25, 60)
    barrier = threading.Barrier(64)
    with ThreadPoolExecutor(max_workers=64) as pool:
        results = list(
            pool.map(lambda _: _attempt(lambda: limiter.check("shared"), barrier), range(64))
        )
    assert sum(results) == 25


def test_per_session_auth_limit_is_atomic_under_concurrency():
    state = _FakeState(
        auth_client_limiter=RateLimiter(10, 60),
        auth_email_limiter=RateLimiter(1000, 60),
        auth_global_limiter=RateLimiter(1000, 60),
    )
    session_id = str(uuid4())
    barrier = threading.Barrier(40)

    def hit(number):
        request = _FakeRequest(state, session_id=session_id)
        return _attempt(
            lambda: check_auth_rate_limits(request, f"atomic-email-{number}@example.com"), barrier
        )

    with ThreadPoolExecutor(max_workers=40) as pool:
        results = list(pool.map(hit, range(40)))
    assert sum(results) == 10


def test_global_auth_limit_is_atomic_under_concurrency():
    state = _FakeState(
        auth_client_limiter=RateLimiter(1000, 60),
        auth_email_limiter=RateLimiter(1000, 60),
        auth_global_limiter=RateLimiter(20, 60),
    )
    barrier = threading.Barrier(50)

    def hit(number):
        request = _FakeRequest(state, session_id=str(uuid4()))
        return _attempt(
            lambda: check_auth_rate_limits(request, f"atomic-global-{number}@example.com"), barrier
        )

    with ThreadPoolExecutor(max_workers=50) as pool:
        results = list(pool.map(hit, range(50)))
    assert sum(results) == 20


# --------------------------------------------------------------------------- isolation/production
def test_authenticated_user_cannot_use_another_users_session(auth_api):
    client = auth_api()
    alice = bootstrap(client, "alice@example.com")
    bob = bootstrap(client, "bob@example.com")

    headers = {
        "Authorization": f"Bearer {alice['access_token']}",
        "X-Session-ID": bob["session_id"],
    }
    r = client.get("/documents", headers=headers)
    assert r.status_code == 403 and r.json()["error"]["code"] == "SESSION_OWNERSHIP_MISMATCH"

    own = {"Authorization": f"Bearer {alice['access_token']}", "X-Session-ID": alice["session_id"]}
    assert client.get("/documents", headers=own).status_code == 200

    stolen_chat = {
        "Authorization": f"Bearer {alice['access_token']}",
        "X-Session-ID": bob["session_id"],
    }
    r = client.post("/chat", headers=stolen_chat, json={"question": "hello?"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "SESSION_OWNERSHIP_MISMATCH"


def test_production_signup_is_neutral_and_sets_no_auth_cookies(auth_api):
    client = auth_api(
        APP_ENV="production",
        DATABASE_URL="postgresql://user:pass@localhost:5432/documind?sslmode=disable",
        EMAIL_PROVIDER="resend",
        RESEND_API_KEY="re_test_key_not_real",
        EMAIL_FROM="DocuMind <noreply@example.com>",
        EMAIL_VERIFICATION_BASE_URL="https://app.example.com/verify-email",
        PASSWORD_RESET_BASE_URL="https://app.example.com/reset-password",
        ALLOWED_ORIGINS="https://app.example.com",
    )
    # TestClient does not run lifespan; inject the local repository so no real DB is contacted.
    client.app.state.auth_repository = MemoryAuthRepository()

    csrf = client.get("/auth/csrf")
    csrf_headers = csrf.headers.get_list("set-cookie")
    csrf_cookie = " ".join(csrf_headers).lower()
    assert "documind_csrf=" in csrf_cookie
    assert "secure" in csrf_cookie and "samesite=lax" in csrf_cookie
    assert "httponly" not in csrf_cookie
    # A Secure cookie is not stored by an http:// TestClient, so copy its value into the jar.
    csrf_value = csrf_headers[0].split(";", 1)[0].split("=", 1)[1]
    client.cookies.clear()
    client.cookies.set("documind_csrf", csrf_value, path="/")

    r = auth_post(client, "/auth/signup", email="secure@example.com", password=PASSWORD)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["verification_required"] is True
    assert "verification_token" not in body
    assert "access_token" not in body and "session_id" not in body
    # No refresh or CSRF auth cookie is issued by signup itself.
    assert not [h for h in r.headers.get_list("set-cookie") if "documind_refresh=" in h.lower()]
    assert not [h for h in r.headers.get_list("set-cookie") if "documind_csrf=" in h.lower()]


def test_refresh_cookie_path_follows_the_api_rewrite_setting(auth_api):
    """The Vercel rewrite serves the API under /api, so the cookie must use that same path."""
    client = auth_api(REFRESH_COOKIE_PATH="/api/auth")
    client.get("/auth/csrf")

    signup = auth_post(client, "/auth/signup", email="rewrite@example.com", password=PASSWORD)
    assert signup.status_code == 201, signup.text
    token = sender(client).verification_tokens[-1][1]
    assert auth_post(client, "/auth/verify-email", token=token).status_code == 200

    r = auth_post(client, "/auth/login", email="rewrite@example.com", password=PASSWORD)
    assert r.status_code == 200, r.text
    issued = [h for h in r.headers.get_list("set-cookie") if "documind_refresh=" in h.lower()]
    assert issued, r.headers.get_list("set-cookie")
    assert "path=/api/auth" in issued[0].lower()

    r = auth_post(client, "/auth/logout")
    assert r.status_code == 200, r.text
    cleared = [h for h in r.headers.get_list("set-cookie") if "documind_refresh=" in h.lower()]
    assert cleared, r.headers.get_list("set-cookie")
    assert "path=/api/auth" in cleared[0].lower()


def test_production_requires_authentication_for_document_routes(auth_api, make_client, monkeypatch):
    dev = auth_api()
    session = bootstrap(dev, "prod@example.com")
    repository = dev.app.state.auth_repository  # created lazily on the first auth request

    prod_settings = {
        "APP_ENV": "production",
        "JWT_SECRET": JWT_SECRET,
        "DATABASE_URL": "postgresql://user:pass@localhost:5432/documind?sslmode=disable",
        "EMAIL_PROVIDER": "resend",
        "RESEND_API_KEY": "re_test_key_not_real",
        "EMAIL_FROM": "DocuMind <noreply@example.com>",
        "EMAIL_VERIFICATION_BASE_URL": "https://app.example.com/verify-email",
        "PASSWORD_RESET_BASE_URL": "https://app.example.com/reset-password",
        "ALLOWED_ORIGINS": "https://app.example.com",
    }
    for name, value in prod_settings.items():
        monkeypatch.setenv(name, value)
    prod = make_client(key="k" * 48, origins="https://app.example.com")
    prod.app.state.auth_repository = repository
    # TestClient does not run lifespan. Without a repository the route would lazily build the
    # PostgreSQL one and try to reach the fake DSN above (503), which is correct product
    # behaviour for production. Inject an in-memory document store to test the auth gate only.
    from app.services.document_repo import MemoryDocumentRepository
    from app.storage.artifacts import LocalArtifactStore

    prod.app.state.document_repository = MemoryDocumentRepository()
    # Production correctly refuses the local artifact store (STORAGE_BACKEND_UNSAFE). This test
    # is about authentication, so inject the dev store instead of configuring real R2.
    prod.app.state.artifact_store = LocalArtifactStore()

    headers = {"X-Session-ID": session["session_id"]}
    r = prod.get("/documents", headers=headers)
    assert r.status_code == 401 and r.json()["error"]["code"] == "AUTH_REQUIRED"

    headers["Authorization"] = f"Bearer {session['access_token']}"
    assert prod.get("/documents", headers=headers).status_code == 200
