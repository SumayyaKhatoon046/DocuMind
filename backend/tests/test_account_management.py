"""D8: session and account management (list, revoke, password change, account deletion)."""
import asyncio
import uuid
from datetime import timedelta

import pytest

from app.auth import tokens
from app.auth.repository import (
    MemoryAuthRepository,
    PostgresAuthRepository,
    SessionRecord,
    UserRecord,
    iso,
    utcnow,
)
from tests.helpers import PDF_MIME, make_pdf

PASSWORD = "CorrectHorseBatteryStaple42"
NEW_PASSWORD = "NewCorrectHorseBattery99"
JWT_SECRET = "jwt-test-secret-" + "j" * 48


class FakeEmailSender:
    def __init__(self):
        self.verification_tokens = []

    def send_verification(self, email, token, settings):
        self.verification_tokens.append((email, token))
        return True

    def send_password_reset(self, email, token, settings):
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


def bootstrap(client, email, password=PASSWORD):
    if not client.cookies.get("documind_csrf"):
        client.get("/auth/csrf")
    signup = auth_post(client, "/auth/signup", email=email, password=password)
    assert signup.status_code == 201, signup.text
    verification_token = client.app.state.email_sender.verification_tokens[-1][1]
    verified = auth_post(client, "/auth/verify-email", token=verification_token)
    assert verified.status_code == 200, verified.text
    login = auth_post(client, "/auth/login", email=email, password=password)
    assert login.status_code == 200, login.text
    return login.json()


def login(client, email, password=PASSWORD):
    response = auth_post(client, "/auth/login", email=email, password=password)
    assert response.status_code == 200, response.text
    return response.json()


def headers(session):
    return {
        "Authorization": f"Bearer {session['access_token']}",
        "X-Session-ID": session["session_id"],
    }


def csrf_headers(client, session):
    return {**headers(session), "X-CSRF-Token": client.cookies.get("documind_csrf")}


def test_session_list_is_owner_scoped_and_marks_the_current_one(auth_api):
    client = auth_api()
    first = bootstrap(client, "sessions@example.com")
    second = login(client, "sessions@example.com")
    other = bootstrap(client, "other-sessions@example.com")

    listed = client.get("/auth/sessions", headers=headers(first))
    assert listed.status_code == 200
    ids = {item["id"] for item in listed.json()["sessions"]}
    # bootstrap leaves the verified signup session active too, so assert containment.
    assert {first["session_id"], second["session_id"]} <= ids
    assert other["session_id"] not in ids
    current = {item["id"]: item["current"] for item in listed.json()["sessions"]}
    assert current[first["session_id"]] is True
    assert current[second["session_id"]] is False


def test_revoke_other_sessions_keeps_the_current_one(auth_api):
    client = auth_api()
    first = bootstrap(client, "revoke@example.com")
    second = login(client, "revoke@example.com")

    revoked = client.post("/auth/sessions/revoke-others", headers=csrf_headers(client, first))
    assert revoked.status_code == 200, revoked.text

    assert client.get("/documents", headers=headers(second)).status_code == 401
    assert client.get("/documents", headers=headers(first)).status_code == 200
    remaining = client.get("/auth/sessions", headers=headers(first)).json()["sessions"]
    assert [item["id"] for item in remaining] == [first["session_id"]]


def test_cannot_revoke_the_current_session_through_the_selected_endpoint(auth_api):
    client = auth_api()
    session = bootstrap(client, "current@example.com")

    response = client.post(
        f"/auth/sessions/{session['session_id']}/revoke",
        headers=csrf_headers(client, session),
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "CANNOT_REVOKE_CURRENT"


def test_cannot_revoke_another_users_session(auth_api):
    client = auth_api()
    alice = bootstrap(client, "alice-sessions@example.com")
    bob = bootstrap(client, "bob-sessions@example.com")

    response = client.post(
        f"/auth/sessions/{bob['session_id']}/revoke", headers=csrf_headers(client, alice)
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "SESSION_NOT_FOUND"
    assert client.get("/documents", headers=headers(bob)).status_code == 200


def test_change_password_verifies_current_revokes_others_and_keeps_current(auth_api):
    client = auth_api()
    first = bootstrap(client, "change@example.com")
    second = login(client, "change@example.com")

    wrong = client.post(
        "/auth/change-password",
        headers=csrf_headers(client, first),
        json={"current_password": "WrongPassword123!", "new_password": NEW_PASSWORD},
    )
    assert wrong.status_code == 401
    assert wrong.json()["error"]["code"] == "INVALID_CREDENTIALS"

    weak = client.post(
        "/auth/change-password",
        headers=csrf_headers(client, first),
        json={"current_password": PASSWORD, "new_password": "short"},
    )
    assert weak.status_code == 400
    assert weak.json()["error"]["code"] == "WEAK_PASSWORD"

    changed = client.post(
        "/auth/change-password",
        headers=csrf_headers(client, first),
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
    )
    assert changed.status_code == 200, changed.text

    assert auth_post(client, "/auth/login", email="change@example.com", password=PASSWORD).status_code == 401
    assert login(client, "change@example.com", NEW_PASSWORD)
    assert client.get("/documents", headers=headers(second)).status_code == 401
    assert client.get("/documents", headers=headers(first)).status_code == 200


def test_delete_account_with_documents_is_refused(auth_api):
    client = auth_api()
    session = bootstrap(client, "documents-delete@example.com")
    uploaded = client.post(
        "/documents/upload",
        headers=headers(session),
        files=[("files", ("a.pdf", make_pdf(["Private text. " * 5]), PDF_MIME))],
    )
    assert uploaded.status_code == 201, uploaded.text
    document_id = uploaded.json()["documents"][0]["document_id"]

    response = client.post(
        "/auth/account/delete",
        headers=csrf_headers(client, session),
        json={"password": PASSWORD},
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "DOCUMENTS_PRESENT"
    assert client.get(f"/documents/{document_id}", headers=headers(session)).status_code == 200
    assert login(client, "documents-delete@example.com")


def test_delete_account_without_documents_removes_user_and_clears_cookie(auth_api):
    client = auth_api()
    session = bootstrap(client, "delete-me@example.com")

    response = client.post(
        "/auth/account/delete",
        headers=csrf_headers(client, session),
        json={"password": PASSWORD},
    )

    assert response.status_code == 200, response.text
    assert client.cookies.get("documind_refresh") is None
    # Account deletion clears the CSRF cookie too; fetch a fresh one for the next POST.
    client.get("/auth/csrf")
    assert auth_post(client, "/auth/login", email="delete-me@example.com", password=PASSWORD).status_code == 401
    assert client.get("/auth/me", headers=headers(session)).status_code == 401


def test_delete_account_requires_the_correct_password(auth_api):
    client = auth_api()
    session = bootstrap(client, "wrong-delete@example.com")

    response = client.post(
        "/auth/account/delete",
        headers=csrf_headers(client, session),
        json={"password": "WrongPassword123!"},
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_CREDENTIALS"
    assert login(client, "wrong-delete@example.com")


@pytest.mark.parametrize(
    "path,body",
    [
        ("/auth/sessions/revoke-others", {}),
        ("/auth/change-password", {"current_password": PASSWORD, "new_password": NEW_PASSWORD}),
        ("/auth/account/delete", {"password": PASSWORD}),
    ],
)
def test_account_routes_require_csrf_and_authentication(auth_api, path, body):
    client = auth_api()
    session = bootstrap(client, "csrf-account@example.com")

    no_auth = client.post(path, json=body)
    assert no_auth.status_code == 401

    no_csrf = client.post(path, headers=headers(session), json=body)
    assert no_csrf.status_code == 403
    assert no_csrf.json()["error"]["code"] == "CSRF_FAILED"


# --------------------------------------------------------------------------- Task 4: atomicity


def _seed_sessions(repo, user, sessions):
    async def seed():
        await repo.create_user(user)
        for session in sessions:
            await repo.create_session(session)

    asyncio.run(seed())


def test_change_password_keeps_current_and_revokes_other_sessions():
    repo = MemoryAuthRepository()
    now = utcnow()
    user = UserRecord(
        id=str(uuid.uuid4()),
        email="atomic@example.com",
        password_hash="old-hash",
        email_verified_at=iso(now),
        created_at=iso(now),
    )
    later = iso(now + timedelta(days=1))
    current = SessionRecord(str(uuid.uuid4()), user.id, iso(now), later)
    other = SessionRecord(str(uuid.uuid4()), user.id, iso(now), later)
    _seed_sessions(repo, user, [current, other])

    asyncio.run(
        repo.change_password_and_revoke_others(
            user.id, "new-hash", current.id, iso(now)
        )
    )

    assert asyncio.run(repo.get_user_by_id(user.id)).password_hash == "new-hash"
    assert asyncio.run(repo.get_session(current.id)) is not None
    assert asyncio.run(repo.get_session(other.id)) is None


def test_postgres_change_password_rolls_back_on_revocation_failure(monkeypatch):
    class Transaction:
        exc_type = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            self.exc_type = exc_type
            return False

    class Connection:
        def __init__(self):
            self.row_factory = None
            self.statements = []
            self.transaction_obj = Transaction()

        async def execute(self, sql, params=None):
            self.statements.append(sql)
            if sql.strip().startswith("UPDATE refresh_tokens"):
                raise RuntimeError("revocation failed")
            return None

        def transaction(self):
            return self.transaction_obj

    connection = Connection()

    class Pool:
        def connection(self, **kwargs):
            class Manager:
                async def __aenter__(self):
                    return connection

                async def __aexit__(self, *args):
                    return False

            return Manager()

    repo = PostgresAuthRepository(
        "postgresql://user:pass@localhost:5432/documind?sslmode=disable",
        "postgresql://user:pass@localhost:5432/documind?sslmode=disable",
    )

    async def fake_pool():
        return Pool()

    monkeypatch.setattr(repo, "_get_pool", fake_pool)

    with pytest.raises(RuntimeError):
        asyncio.run(
            repo.change_password_and_revoke_others(
                "user-1", "new-hash", "current-session", iso(utcnow())
            )
        )

    assert connection.statements[0].strip().startswith("UPDATE users")
    assert connection.transaction_obj.exc_type is RuntimeError


# --------------------------------------------------------------------------- Task 2: atomic account deletion


def test_memory_delete_user_if_no_documents():
    repo = MemoryAuthRepository()
    now = utcnow()
    user = UserRecord(
        id=str(uuid.uuid4()),
        email="atomic-delete@example.com",
        password_hash="hash",
        email_verified_at=iso(now),
        created_at=iso(now),
    )
    asyncio.run(repo.create_user(user))

    async def one_document(_user_id):
        return 1

    assert asyncio.run(repo.delete_user_if_no_documents(user.id, one_document)) == 1
    assert asyncio.run(repo.get_user_by_id(user.id)) is not None

    async def no_documents(_user_id):
        return 0

    assert asyncio.run(repo.delete_user_if_no_documents(user.id, no_documents)) == 0
    assert asyncio.run(repo.get_user_by_id(user.id)) is None


class _Transaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _Cursor:
    def __init__(self, row):
        self._row = row

    async def fetchone(self):
        return self._row


@pytest.mark.parametrize("document_count", [0, 2])
def test_postgres_account_delete_locks_user_before_counting(monkeypatch, document_count):
    class Connection:
        def __init__(self):
            self.row_factory = None
            self.statements = []

        async def execute(self, sql, params=None):
            self.statements.append(sql)
            stripped = sql.strip()
            if stripped.startswith("SELECT id FROM users"):
                return _Cursor({"id": "user-1"})
            if stripped.startswith("SELECT count(*)"):
                return _Cursor({"total": document_count})
            return _Cursor(None)

        def transaction(self):
            return _Transaction()

    connection = Connection()

    class Pool:
        def connection(self, **kwargs):
            class Manager:
                async def __aenter__(self):
                    return connection

                async def __aexit__(self, *args):
                    return False

            return Manager()

    repo = PostgresAuthRepository(
        "postgresql://user:pass@localhost:5432/documind?sslmode=disable",
        "postgresql://user:pass@localhost:5432/documind?sslmode=disable",
    )

    async def fake_pool():
        return Pool()

    monkeypatch.setattr(repo, "_get_pool", fake_pool)

    assert asyncio.run(repo.delete_user_if_no_documents("user-1")) == document_count
    assert connection.statements[0].strip().startswith("SELECT id FROM users")
    assert "FOR UPDATE" in connection.statements[0]
    assert connection.statements[1].strip().startswith("SELECT count(*)")
    deletes = [s for s in connection.statements if s.strip().startswith("DELETE")]
    assert len(deletes) == (1 if document_count == 0 else 0)


def test_upload_rollback_cleans_artifacts_after_fk_failure(auth_api):
    from fastapi.testclient import TestClient
    from psycopg.errors import ForeignKeyViolation

    from app.services.documents import _load_registry
    from app.services.locks import get_scope_gate
    from app.services.paths import uploads_dir
    from app.services.document_repo import MemoryDocumentRepository

    class FkFailingRepository(MemoryDocumentRepository):
        async def create(self, record):
            raise ForeignKeyViolation("insert violates foreign key constraint")

    client = auth_api()
    session_id = str(uuid.uuid4())
    headers = {"X-Session-ID": session_id}
    client.app.state.document_repository = FkFailingRepository()
    safe = TestClient(client.app, raise_server_exceptions=False)

    response = safe.post(
        "/documents/upload",
        headers=headers,
        files=[("files", ("a.pdf", make_pdf(["Text. " * 5]), PDF_MIME))],
    )

    assert response.status_code == 500
    assert _load_registry(session_id) == []
    assert not uploads_dir(session_id).exists() or not any(uploads_dir(session_id).iterdir())
    assert get_scope_gate(session_id).is_broken() is False
