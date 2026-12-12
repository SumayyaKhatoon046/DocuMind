"""Batch 2 Group 2: atomic password reset/verification and neutral, sessionless signup.

All storage is the in-memory repository or a fake connection that records SQL. No
PostgreSQL, SMTP, Resend or other external service is contacted.
"""
import asyncio
import logging
import uuid
from datetime import timedelta

import pytest

from app.auth import service, tokens
from app.auth.repository import (
    EmailTokenRecord,
    MemoryAuthRepository,
    PostgresAuthRepository,
    RefreshRecord,
    SessionRecord,
    UserRecord,
    iso,
    utcnow,
)
from app.config import Settings
from app.errors import AppError

PASSWORD = "CorrectHorseBatteryStaple42"
NEW_PASSWORD = "NewCorrectHorseBattery99!"
JWT_SECRET = "jwt-test-secret-" + "j" * 48
LOCAL_DSN = "postgresql://user:pass@localhost:5432/documind?sslmode=disable"


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        app_env="development",
        jwt_secret=JWT_SECRET,
        email_provider="",
    )


def _user(email: str = "atomic@example.com", *, verified: bool = False, password_hash: str = "old-hash") -> UserRecord:
    now = utcnow()
    return UserRecord(
        id=str(uuid.uuid4()),
        email=email,
        password_hash=password_hash,
        email_verified_at=iso(now) if verified else None,
        created_at=iso(now),
    )


def _add_token(repo, user, kind: str, *, raw: str | None = None, expires_at=None):
    raw = raw or tokens.new_opaque_token()
    now = utcnow()
    asyncio.run(
        repo.create_email_token(
            EmailTokenRecord(
                token_hash=tokens.hash_token(raw),
                user_id=user.id,
                kind=kind,
                expires_at=iso(expires_at or now + timedelta(hours=1)),
                created_at=iso(now),
            )
        )
    )
    return raw


def _add_session(repo, user):
    now = utcnow()
    session = SessionRecord(
        id=str(uuid.uuid4()),
        user_id=user.id,
        created_at=iso(now),
        expires_at=iso(now + timedelta(days=1)),
    )
    raw = tokens.new_opaque_token()
    record = RefreshRecord(
        token_hash=tokens.hash_token(raw),
        user_id=user.id,
        session_id=session.id,
        family_id=tokens.new_uuid(),
        expires_at=iso(now + timedelta(days=30)),
        created_at=iso(now),
    )
    asyncio.run(repo.create_session(session))
    asyncio.run(repo.create_refresh_token(record))
    return session, raw


# --------------------------------------------------------------- Task 5: password reset
def test_reset_password_consumes_token_updates_hash_and_revokes_every_session():
    repo = MemoryAuthRepository()
    user = _user()
    asyncio.run(repo.create_user(user))
    first, first_raw = _add_session(repo, user)
    second, second_raw = _add_session(repo, user)
    raw = _add_token(repo, user, "password_reset")

    asyncio.run(service.reset_password(repo, _settings(), raw, NEW_PASSWORD))

    stored = asyncio.run(repo.get_user_by_id(user.id))
    assert stored.password_hash.startswith("$argon2id$")
    assert asyncio.run(repo.get_session(first.id)) is None
    assert asyncio.run(repo.get_session(second.id)) is None
    assert repo._refresh[tokens.hash_token(first_raw)].revoked_at is not None
    assert repo._refresh[tokens.hash_token(second_raw)].revoked_at is not None
    assert repo._email_tokens[tokens.hash_token(raw)].consumed_at is not None

    # A consumed token cannot be replayed.
    with pytest.raises(AppError) as exc:
        asyncio.run(service.reset_password(repo, _settings(), raw, "AnotherPassword12!"))
    assert exc.value.status_code == 400 and exc.value.code == "INVALID_RESET_TOKEN"


def test_reset_password_hash_failure_does_not_consume_the_token():
    repo = MemoryAuthRepository()
    user = _user()
    asyncio.run(repo.create_user(user))
    raw = _add_token(repo, user, "password_reset")

    async def exploding_hash(_password):
        raise RuntimeError("hashing failed")

    original = service._hash_password
    service._hash_password = exploding_hash
    try:
        with pytest.raises(RuntimeError, match="hashing failed"):
            asyncio.run(service.reset_password(repo, _settings(), raw, NEW_PASSWORD))
    finally:
        service._hash_password = original

    assert repo._email_tokens[tokens.hash_token(raw)].consumed_at is None
    assert asyncio.run(repo.get_user_by_id(user.id)).password_hash == "old-hash"

    # The same token still works once hashing recovers.
    asyncio.run(service.reset_password(repo, _settings(), raw, NEW_PASSWORD))
    assert asyncio.run(repo.get_user_by_id(user.id)).password_hash != "old-hash"


class _PasswordWriteFails(MemoryAuthRepository):
    def _set_password_locked(self, user_id: str, password_hash: str) -> None:
        raise RuntimeError("password write failed")


class _RevocationFails(MemoryAuthRepository):
    def _revoke_all_locked(self, user_id: str, at: str) -> None:
        raise RuntimeError("revocation failed")


def test_reset_password_update_failure_rolls_back_token_consumption():
    repo = _PasswordWriteFails()
    user = _user()
    asyncio.run(repo.create_user(user))
    session, _ = _add_session(repo, user)
    raw = _add_token(repo, user, "password_reset")

    with pytest.raises(RuntimeError, match="password write failed"):
        asyncio.run(service.reset_password(repo, _settings(), raw, NEW_PASSWORD))

    assert repo._email_tokens[tokens.hash_token(raw)].consumed_at is None
    assert asyncio.run(repo.get_user_by_id(user.id)).password_hash == "old-hash"
    assert asyncio.run(repo.get_session(session.id)) is not None


def test_reset_password_revocation_failure_rolls_back_the_whole_reset():
    repo = _RevocationFails()
    user = _user()
    asyncio.run(repo.create_user(user))
    session, refresh_raw = _add_session(repo, user)
    raw = _add_token(repo, user, "password_reset")

    with pytest.raises(RuntimeError, match="revocation failed"):
        asyncio.run(service.reset_password(repo, _settings(), raw, NEW_PASSWORD))

    # Neither the token nor the password nor the session was changed.
    assert repo._email_tokens[tokens.hash_token(raw)].consumed_at is None
    assert asyncio.run(repo.get_user_by_id(user.id)).password_hash == "old-hash"
    assert asyncio.run(repo.get_session(session.id)) is not None
    assert repo._refresh[tokens.hash_token(refresh_raw)].revoked_at is None


def test_concurrent_reset_attempts_have_exactly_one_winner():
    repo = MemoryAuthRepository()
    user = _user()
    asyncio.run(repo.create_user(user))
    raw = _add_token(repo, user, "password_reset")
    token_hash = tokens.hash_token(raw)

    async def scenario():
        return await asyncio.gather(
            repo.reset_password_with_token(token_hash, "hash-one", iso(utcnow())),
            repo.reset_password_with_token(token_hash, "hash-two", iso(utcnow())),
        )

    results = asyncio.run(scenario())
    assert results.count(user.id) == 1 and results.count(None) == 1
    assert asyncio.run(repo.get_user_by_id(user.id)).password_hash in {"hash-one", "hash-two"}
    assert repo._email_tokens[token_hash].consumed_at is not None


def test_expired_and_wrong_kind_reset_tokens_are_rejected():
    repo = MemoryAuthRepository()
    user = _user()
    asyncio.run(repo.create_user(user))
    expired = _add_token(repo, user, "password_reset", expires_at=utcnow() - timedelta(seconds=1))
    wrong_kind = _add_token(repo, user, "verify_email")

    for token in (expired, wrong_kind):
        with pytest.raises(AppError) as exc:
            asyncio.run(service.reset_password(repo, _settings(), token, NEW_PASSWORD))
        assert exc.value.code == "INVALID_RESET_TOKEN"
    assert asyncio.run(repo.get_user_by_id(user.id)).password_hash == "old-hash"


# ----------------------------------------------------------- Task 5: email verification
def test_verify_email_consumes_token_and_marks_the_user_verified():
    repo = MemoryAuthRepository()
    user = _user()
    asyncio.run(repo.create_user(user))
    raw = _add_token(repo, user, "verify_email")

    asyncio.run(service.verify_email(repo, raw))

    stored = asyncio.run(repo.get_user_by_id(user.id))
    assert stored.email_verified_at is not None
    assert repo._email_tokens[tokens.hash_token(raw)].consumed_at is not None
    with pytest.raises(AppError) as exc:
        asyncio.run(service.verify_email(repo, raw))
    assert exc.value.code == "INVALID_VERIFICATION_TOKEN"


def test_verify_email_preserves_an_existing_verification_timestamp():
    repo = MemoryAuthRepository()
    user = _user(verified=True)
    asyncio.run(repo.create_user(user))
    original = user.email_verified_at
    raw = _add_token(repo, user, "verify_email")

    asyncio.run(service.verify_email(repo, raw))

    assert asyncio.run(repo.get_user_by_id(user.id)).email_verified_at == original


class _VerificationWriteFails(MemoryAuthRepository):
    def _mark_verified_locked(self, user_id: str, at: str) -> None:
        raise RuntimeError("verification write failed")


def test_verification_state_write_failure_rolls_back_token_consumption():
    repo = _VerificationWriteFails()
    user = _user()
    asyncio.run(repo.create_user(user))
    raw = _add_token(repo, user, "verify_email")

    with pytest.raises(RuntimeError, match="verification write failed"):
        asyncio.run(service.verify_email(repo, raw))

    assert repo._email_tokens[tokens.hash_token(raw)].consumed_at is None
    assert asyncio.run(repo.get_user_by_id(user.id)).email_verified_at is None


def test_concurrent_verification_attempts_remain_consistent():
    repo = MemoryAuthRepository()
    user = _user()
    asyncio.run(repo.create_user(user))
    raw = _add_token(repo, user, "verify_email")
    token_hash = tokens.hash_token(raw)

    async def scenario():
        return await asyncio.gather(
            repo.verify_email_with_token(token_hash, iso(utcnow())),
            repo.verify_email_with_token(token_hash, iso(utcnow())),
        )

    results = asyncio.run(scenario())
    assert results.count(user.id) == 1 and results.count(None) == 1
    assert asyncio.run(repo.get_user_by_id(user.id)).email_verified_at is not None
    assert repo._email_tokens[token_hash].consumed_at is not None


# ------------------------------------------------------- Task 5: PostgreSQL transactions
class _Transaction:
    def __init__(self):
        self.entered = 0
        self.exc_type = None

    async def __aenter__(self):
        self.entered += 1
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.exc_type = exc_type
        return False


class _Cursor:
    def __init__(self, row=None):
        self._row = row

    async def fetchone(self):
        return self._row

    async def fetchall(self):
        return []


class _Connection:
    def __init__(self, row=None, fail_on: str | None = None):
        self.row_factory = None
        self.statements: list[str] = []
        self.params: list[tuple | None] = []
        self.transaction_obj = _Transaction()
        self._row = row
        self._fail_on = fail_on

    async def execute(self, sql, params=None):
        self.statements.append(sql)
        self.params.append(params)
        if self._fail_on and self._fail_on in sql:
            raise RuntimeError("database write failed")
        return _Cursor(self._row)

    def transaction(self):
        return self.transaction_obj


class _Pool:
    def __init__(self, connection):
        self._connection = connection

    def connection(self, **_kwargs):
        connection = self._connection

        class _Manager:
            async def __aenter__(self):
                return connection

            async def __aexit__(self, *args):
                return False

        return _Manager()


def _postgres_repo(connection):
    repo = PostgresAuthRepository(LOCAL_DSN, LOCAL_DSN)

    async def fake_pool():
        return _Pool(connection)

    repo._get_pool = fake_pool
    return repo


def _token_row(user_id="user-1", *, consumed_at=None, expires_in_hours=1):
    return {
        "user_id": user_id,
        "expires_at": utcnow() + timedelta(hours=expires_in_hours),
        "consumed_at": consumed_at,
    }


def test_postgres_reset_runs_every_write_in_one_transaction():
    connection = _Connection(row=_token_row())
    repo = _postgres_repo(connection)

    assert asyncio.run(
        repo.reset_password_with_token("token-1", "new-hash", iso(utcnow()))
    ) == "user-1"

    assert connection.transaction_obj.entered == 1
    assert connection.transaction_obj.exc_type is None
    statements = [statement.strip() for statement in connection.statements]
    assert statements[0].startswith("SELECT user_id, expires_at, consumed_at")
    assert "FOR UPDATE" in statements[0]
    assert statements[1].startswith("UPDATE email_tokens SET consumed_at")
    assert statements[2].startswith("UPDATE users SET password_hash")
    assert statements[3].startswith("UPDATE refresh_tokens")
    assert statements[4].startswith("UPDATE auth_sessions")
    # Refresh tokens are revoked before sessions everywhere.
    assert statements.index(statements[3]) < statements.index(statements[4])


def test_postgres_reset_rolls_back_when_session_revocation_fails():
    connection = _Connection(row=_token_row(), fail_on="UPDATE refresh_tokens")
    repo = _postgres_repo(connection)

    with pytest.raises(RuntimeError, match="database write failed"):
        asyncio.run(repo.reset_password_with_token("token-1", "new-hash", iso(utcnow())))

    assert connection.transaction_obj.exc_type is RuntimeError
    # The token update is inside the failed transaction, so PostgreSQL rolls it back.
    assert any(
        statement.strip().startswith("UPDATE email_tokens") for statement in connection.statements
    )


def test_postgres_reset_rejects_a_consumed_or_expired_token_without_writing():
    for row in (_token_row(consumed_at=utcnow()), _token_row(expires_in_hours=-1)):
        connection = _Connection(row=row)
        repo = _postgres_repo(connection)
        assert asyncio.run(
            repo.reset_password_with_token("token-1", "new-hash", iso(utcnow()))
        ) is None
        assert not any(
            statement.strip().startswith("UPDATE") for statement in connection.statements
        )


def test_postgres_verification_runs_both_writes_in_one_transaction():
    connection = _Connection(row=_token_row())
    repo = _postgres_repo(connection)

    assert asyncio.run(repo.verify_email_with_token("token-1", iso(utcnow()))) == "user-1"

    assert connection.transaction_obj.entered == 1
    assert connection.transaction_obj.exc_type is None
    statements = [statement.strip() for statement in connection.statements]
    assert statements[0].startswith("SELECT user_id, expires_at, consumed_at")
    assert "FOR UPDATE" in statements[0]
    assert statements[1].startswith("UPDATE email_tokens SET consumed_at")
    assert statements[2].startswith("UPDATE users SET email_verified_at")
    assert "COALESCE(email_verified_at" in statements[2]


def test_postgres_verification_rolls_back_when_the_state_update_fails():
    connection = _Connection(row=_token_row(), fail_on="UPDATE users")
    repo = _postgres_repo(connection)

    with pytest.raises(RuntimeError, match="database write failed"):
        asyncio.run(repo.verify_email_with_token("token-1", iso(utcnow())))

    assert connection.transaction_obj.exc_type is RuntimeError
    assert any(
        statement.strip().startswith("UPDATE email_tokens") for statement in connection.statements
    )


# --------------------------------------------------------------- Task 9 + 4: signup API
class FakeEmailSender:
    def __init__(self, *, succeed: bool = True):
        self.succeed = succeed
        self.verification_tokens = []
        self.reset_tokens = []

    def send_verification(self, email, token, settings):
        if not self.succeed:
            return False
        self.verification_tokens.append((email, token))
        return True

    def send_password_reset(self, email, token, settings):
        if not self.succeed:
            return False
        self.reset_tokens.append((email, token))
        return True


@pytest.fixture
def auth_api(make_api):
    def _make(**env):
        defaults = {"JWT_SECRET": JWT_SECRET}
        defaults.update({k.upper(): str(v) for k, v in env.items()})
        client = make_api(**defaults)
        client.app.state.email_sender = FakeEmailSender()
        return client

    return _make


def auth_post(client, path, **body):
    token = client.cookies.get("documind_csrf")
    headers = {"X-CSRF-Token": token} if token else {}
    return client.post(path, headers=headers, json=body)


def _signup(client, email, password=PASSWORD):
    if not client.cookies.get("documind_csrf"):
        client.get("/auth/csrf")
    return auth_post(client, "/auth/signup", email=email, password=password)


def _bootstrap(client, email, password=PASSWORD):
    signup = _signup(client, email, password)
    assert signup.status_code == 201, signup.text
    token = client.app.state.email_sender.verification_tokens[-1][1]
    assert auth_post(client, "/auth/verify-email", token=token).status_code == 200
    login = auth_post(client, "/auth/login", email=email, password=password)
    assert login.status_code == 200, login.text
    return login.json()


def _headers(session):
    return {
        "Authorization": f"Bearer {session['access_token']}",
        "X-Session-ID": session["session_id"],
    }


NEUTRAL_BODY = {
    "message": (
        "If this email can be registered, a verification link will be sent. "
        "Verify your email before signing in."
    ),
    "verification_required": True,
}


def test_signup_returns_a_neutral_body_and_creates_no_session_or_cookie(auth_api):
    client = auth_api()
    response = _signup(client, "new-signup@example.com")

    assert response.status_code == 201
    assert response.json() == NEUTRAL_BODY
    assert "access_token" not in response.json() and "session_id" not in response.json()
    assert not [
        header for header in response.headers.get_list("set-cookie")
        if "documind_refresh=" in header.lower()
    ]
    assert not [
        header for header in response.headers.get_list("set-cookie")
        if "documind_csrf=" in header.lower()
    ]

    repo = client.app.state.auth_repository
    user = asyncio.run(repo.get_user_by_email("new-signup@example.com"))
    assert user.email_verified_at is None
    assert asyncio.run(repo.list_active_session_ids(user.id)) == []
    assert not [record for record in repo._refresh.values() if record.user_id == user.id]


def test_signup_then_login_is_blocked_until_verification_then_normal_login_works(auth_api):
    client = auth_api()
    assert _signup(client, "gated@example.com").status_code == 201

    blocked = auth_post(client, "/auth/login", email="gated@example.com", password=PASSWORD)
    assert blocked.status_code == 403
    assert blocked.json()["error"]["code"] == "EMAIL_NOT_VERIFIED"

    token = client.app.state.email_sender.verification_tokens[-1][1]
    assert auth_post(client, "/auth/verify-email", token=token).status_code == 200

    session = auth_post(client, "/auth/login", email="gated@example.com", password=PASSWORD)
    assert session.status_code == 200
    me = client.get("/auth/me", headers=_headers(session.json()))
    assert me.status_code == 200 and me.json()["user"]["email_verified"] is True


def test_duplicate_signup_is_identical_and_does_not_touch_the_existing_account(auth_api):
    client = auth_api()
    sender = client.app.state.email_sender
    first = _signup(client, "duplicate@example.com", PASSWORD)
    assert first.status_code == 201
    repo = client.app.state.auth_repository
    user = asyncio.run(repo.get_user_by_email("duplicate@example.com"))
    original_hash = user.password_hash

    second = _signup(client, "duplicate@example.com", NEW_PASSWORD)

    assert second.status_code == 201
    assert second.json() == first.json() == NEUTRAL_BODY
    assert len(sender.verification_tokens) == 1
    stored = asyncio.run(repo.get_user_by_email("duplicate@example.com"))
    assert stored.password_hash == original_hash
    assert stored.email_verified_at is None
    assert asyncio.run(repo.list_active_session_ids(stored.id)) == []


def test_duplicate_signup_for_a_verified_user_sends_no_email_and_keeps_sessions(auth_api):
    client = auth_api()
    sender = client.app.state.email_sender
    session = _bootstrap(client, "verified-duplicate@example.com")
    sent_before = len(sender.verification_tokens)

    response = _signup(client, "verified-duplicate@example.com", NEW_PASSWORD)

    assert response.status_code == 201
    assert response.json() == NEUTRAL_BODY
    assert len(sender.verification_tokens) == sent_before
    # The existing login session is untouched and the old password still works.
    assert client.get("/auth/me", headers=_headers(session)).status_code == 200
    assert auth_post(client, "/auth/login", email="verified-duplicate@example.com", password=PASSWORD).status_code == 200
    assert auth_post(client, "/auth/login", email="verified-duplicate@example.com", password=NEW_PASSWORD).status_code == 401


def test_duplicate_signup_for_an_unverified_user_does_not_replace_the_token(auth_api):
    client = auth_api()
    sender = client.app.state.email_sender
    assert _signup(client, "unverified-duplicate@example.com").status_code == 201
    token = sender.verification_tokens[-1][1]

    duplicate = _signup(client, "unverified-duplicate@example.com", NEW_PASSWORD)

    assert duplicate.status_code == 201 and duplicate.json() == NEUTRAL_BODY
    assert len(sender.verification_tokens) == 1
    # The original token is still the live one: no resend, no replacement.
    assert auth_post(client, "/auth/verify-email", token=token).status_code == 200


def test_signup_delivery_failure_looks_exactly_like_success(auth_api):
    healthy = auth_api()
    healthy_response = _signup(healthy, "delivery-ok@example.com")
    assert healthy_response.status_code == 201

    failing = auth_api(
        EMAIL_PROVIDER="resend",
        RESEND_API_KEY="re_test_key_not_real",
        EMAIL_FROM="DocuMind <noreply@example.com>",
    )
    failing.app.state.email_sender = FakeEmailSender(succeed=False)
    failed_response = _signup(failing, "delivery-fail@example.com")

    assert failed_response.status_code == 201
    assert failed_response.json() == healthy_response.json() == NEUTRAL_BODY
    assert "email" not in failed_response.text.lower() or "email can be registered" in failed_response.text.lower()
    assert "verification_token" not in failed_response.json()


def test_signup_rate_limit_still_applies(auth_api):
    client = auth_api(AUTH_EMAIL_RATE_LIMIT_PER_MINUTE=1)
    assert _signup(client, "signup-rate@example.com").status_code == 201
    limited = _signup(client, "signup-rate@example.com")
    assert limited.status_code == 429 and limited.json()["error"]["code"] == "RATE_LIMITED"


# ------------------------------------------------- Task 4: service-level delivery semantics
def test_new_email_creates_an_account_and_sends_verification_once():
    repo = MemoryAuthRepository()
    sender = FakeEmailSender()

    result = asyncio.run(service.signup(repo, sender, _settings(), "fresh@example.com", PASSWORD))

    assert result.created is True and result.email_sent is True
    assert result.verification_token is not None
    assert len(sender.verification_tokens) == 1
    user = asyncio.run(repo.get_user_by_email("fresh@example.com"))
    assert user.email_verified_at is None
    # The raw token is never stored; only its hash is.
    raw = sender.verification_tokens[0][1]
    assert raw not in repo._email_tokens
    assert tokens.hash_token(raw) in repo._email_tokens


def test_existing_verified_email_is_neutral_and_sends_nothing():
    repo = MemoryAuthRepository()
    user = _user("known-verified@example.com", verified=True)
    asyncio.run(repo.create_user(user))
    sender = FakeEmailSender()

    result = asyncio.run(
        service.signup(repo, sender, _settings(), "known-verified@example.com", NEW_PASSWORD)
    )

    assert result.created is False and result.email_sent is False
    assert result.verification_token is None
    assert sender.verification_tokens == []
    assert asyncio.run(repo.get_user_by_email("known-verified@example.com")) == user


def test_existing_unverified_email_is_neutral_and_does_not_resend():
    repo = MemoryAuthRepository()
    sender = FakeEmailSender()
    first = asyncio.run(service.signup(repo, sender, _settings(), "known-unverified@example.com", PASSWORD))
    stored_after_first = dict(repo._email_tokens)
    raw = sender.verification_tokens[0][1]

    second = asyncio.run(
        service.signup(repo, sender, _settings(), "known-unverified@example.com", NEW_PASSWORD)
    )

    assert second.created is False and second.email_sent is False
    assert len(sender.verification_tokens) == 1
    assert repo._email_tokens == stored_after_first
    # The first token is still valid.
    asyncio.run(service.verify_email(repo, raw))
    assert asyncio.run(repo.get_user_by_email("known-unverified@example.com")).email_verified_at is not None


def test_racing_signups_for_one_address_create_one_account_and_one_email():
    repo = MemoryAuthRepository()
    sender = FakeEmailSender()
    settings = _settings()
    email = "race@example.com"

    async def scenario():
        return await asyncio.gather(
            service.signup(repo, sender, settings, email, PASSWORD),
            service.signup(repo, sender, settings, email, NEW_PASSWORD),
        )

    first, second = asyncio.run(scenario())

    assert [first.created, second.created].count(True) == 1
    assert [first.created, second.created].count(False) == 1
    assert len(sender.verification_tokens) == 1
    users = [record for record in repo._users.values() if record.email == email]
    assert len(users) == 1


def test_raw_tokens_are_never_logged(caplog):
    repo = MemoryAuthRepository()
    user = _user()
    asyncio.run(repo.create_user(user))
    reset_raw = _add_token(repo, user, "password_reset")
    verify_raw = _add_token(repo, user, "verify_email")

    with caplog.at_level(logging.DEBUG):
        asyncio.run(service.reset_password(repo, _settings(), reset_raw, NEW_PASSWORD))
        asyncio.run(service.verify_email(repo, verify_raw))

    assert reset_raw not in caplog.text
    assert verify_raw not in caplog.text
