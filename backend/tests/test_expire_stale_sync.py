"""Task 5 residual: expired (PROCESSING_INTERRUPTED) documents must sync to the
document repository, for both the in-memory and PostgreSQL implementations.

No live database or external service: PostgreSQL is exercised through a fake pool that
captures SQL + bound parameters, the memory repository is the dev/test store, and all
storage lives in per-test tmp directories.
"""
import asyncio
import uuid
from datetime import datetime, timezone

import pytest

from app.config import get_settings
from app.schemas import DocumentOut, DocumentStatus
from app.services import documents as document_service
from app.services.chat import _load_ready
from app.services.document_repo import (
    DocumentRecord,
    MemoryDocumentRepository,
    PostgresDocumentRepository,
)
from app.storage.artifacts import LocalArtifactStore
from tests.helpers import PDF_MIME, make_pdf

PASSWORD = "CorrectHorseBatteryStaple42"
JWT = "jwt-test-secret-" + "j" * 48
OLD = "2020-01-01T00:00:00+00:00"


class _FakeEmailSender:
    def __init__(self):
        self.verification_tokens = []

    def send_verification(self, email, token, settings):
        self.verification_tokens.append((email, token))
        return True

    def send_password_reset(self, email, token, settings):
        return True


def _csrf_headers(client):
    if not client.cookies.get("documind_csrf"):
        client.get("/auth/csrf")
    return {"X-CSRF-Token": client.cookies.get("documind_csrf")}


def _bootstrap(client, email):
    headers = _csrf_headers(client)
    r = client.post("/auth/signup", headers=headers, json={"email": email, "password": PASSWORD})
    assert r.status_code == 201, r.text
    token = client.app.state.email_sender.verification_tokens[-1][1]
    assert client.post("/auth/verify-email", headers=headers, json={"token": token}).status_code == 200
    login = client.post("/auth/login", headers=headers, json={"email": email, "password": PASSWORD})
    assert login.status_code == 200, login.text
    return login.json()


def _stale_doc(document_id: str) -> DocumentOut:
    return DocumentOut(
        document_id=document_id,
        filename="interrupted.pdf",
        file_type="pdf",
        size_bytes=10,
        status=DocumentStatus.PROCESSING,
        created_at=OLD,
        updated_at=OLD,
    )


def _record(document_id: str, session_id: str, user_id: str, status: str = "processing") -> DocumentRecord:
    return DocumentRecord(
        document_id=document_id,
        session_id=session_id,
        user_id=user_id,
        filename="interrupted.pdf",
        file_type="pdf",
        size_bytes=10,
        object_key=f"users/{user_id}/documents/{document_id}/upload.pdf",
        status=status,
        created_at=OLD,
    )


def _seed_stale(client, session, user_id, document_id):
    """Registry says stale-processing; repository row agrees. Both await the read path."""
    # The document repository is created lazily on the first documents request
    # (app.state is populated by lifespan only under `with TestClient(...)`).
    assert client.get("/documents", headers=_auth_headers(client, session)).status_code == 200
    document_service._save_registry(session["session_id"], [_stale_doc(document_id)])
    asyncio.run(
        client.app.state.document_repository.create(
            _record(document_id, session["session_id"], user_id)
        )
    )


def _repo_record(client, session, user_id, document_id):
    return asyncio.run(
        client.app.state.document_repository.get(session["session_id"], document_id, user_id)
    )


def _auth_headers(client, session):
    return {
        "Authorization": f"Bearer {session['access_token']}",
        "X-Session-ID": session["session_id"],
    }


# --------------------------------------------------------------------------- sink collection
def test_expire_stale_collects_only_newly_expired_into_sink():
    stale = _stale_doc(str(uuid.uuid4()))
    fresh = _stale_doc(str(uuid.uuid4()))
    fresh.updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    sink: list[DocumentOut] = []
    assert document_service._expire_stale([stale, fresh], sink) is True
    assert sink == [stale]
    assert stale.status == DocumentStatus.FAILED
    assert stale.error_code == "PROCESSING_INTERRUPTED"
    assert fresh.status == DocumentStatus.PROCESSING
    # Backwards-compatible single-argument call still returns the bool.
    assert document_service._expire_stale([_stale_doc(str(uuid.uuid4()))]) is True


# --------------------------------------------------------------------------- memory repository
def test_list_documents_syncs_interrupted_expiry_to_memory_repository(make_api):
    client = make_api(JWT_SECRET=JWT)
    client.app.state.email_sender = _FakeEmailSender()
    session = _bootstrap(client, "expire-list@example.com")
    document_id = str(uuid.uuid4())
    _seed_stale(client, session, session["user"]["id"], document_id)

    r = client.get("/documents", headers=_auth_headers(client, session))
    assert r.status_code == 200, r.text
    docs = r.json()["documents"]
    assert len(docs) == 1
    assert docs[0]["status"] == "failed"
    assert docs[0]["error_code"] == "PROCESSING_INTERRUPTED"

    record = _repo_record(client, session, session["user"]["id"], document_id)
    assert record is not None and record.status == "failed"

    # Idempotent: a second read stays consistent and successful.
    r2 = client.get("/documents", headers=_auth_headers(client, session))
    assert r2.status_code == 200
    assert _repo_record(client, session, session["user"]["id"], document_id).status == "failed"


def test_status_endpoint_syncs_interrupted_expiry_to_memory_repository(make_api):
    client = make_api(JWT_SECRET=JWT)
    client.app.state.email_sender = _FakeEmailSender()
    session = _bootstrap(client, "expire-status@example.com")
    document_id = str(uuid.uuid4())
    _seed_stale(client, session, session["user"]["id"], document_id)

    r = client.get(
        f"/documents/{document_id}/status", headers=_auth_headers(client, session)
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "failed" and body["error_code"] == "PROCESSING_INTERRUPTED"
    assert _repo_record(client, session, session["user"]["id"], document_id).status == "failed"


def test_upload_syncs_preexisting_interrupted_documents(make_api):
    """save_uploads pre-check/register expiries are synced before the 201 returns."""
    client = make_api(JWT_SECRET=JWT)
    client.app.state.email_sender = _FakeEmailSender()
    session = _bootstrap(client, "expire-upload@example.com")
    document_id = str(uuid.uuid4())
    _seed_stale(client, session, session["user"]["id"], document_id)

    pdf = make_pdf(["A brand new policy document. "])
    r = client.post(
        "/documents/upload",
        headers=_auth_headers(client, session),
        files=[("files", ("new.pdf", pdf, PDF_MIME))],
    )
    assert r.status_code == 201, r.text
    record = _repo_record(client, session, session["user"]["id"], document_id)
    assert record is not None and record.status == "failed"


def test_sync_helper_is_owner_scoped_for_memory_repository():
    repo = MemoryDocumentRepository()
    session_id, user_id, other_user = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    document_id = str(uuid.uuid4())
    repo.seed(_record(document_id, session_id, user_id))
    expired = _stale_doc(document_id)
    expired.status = DocumentStatus.FAILED
    expired.error_code = "PROCESSING_INTERRUPTED"
    expired.error = "Processing was interrupted (the server may have restarted). Please upload again."
    expired.updated_at = "2026-12-10T00:00:00+00:00"

    # Wrong owner: no-op. Wrong session: no-op. Correct pair: synced.
    asyncio.run(document_service.sync_interrupted_documents(repo, [(session_id, expired)], user_id=other_user))
    assert asyncio.run(repo.get(session_id, document_id, user_id)).status == "processing"
    asyncio.run(document_service.sync_interrupted_documents(repo, [(str(uuid.uuid4()), expired)], user_id=user_id))
    assert asyncio.run(repo.get(session_id, document_id, user_id)).status == "processing"
    asyncio.run(document_service.sync_interrupted_documents(repo, [(session_id, expired)], user_id=user_id))
    assert asyncio.run(repo.get(session_id, document_id, user_id)).status == "failed"


# --------------------------------------------------------------------------- chat sink path
def test_chat_load_ready_collects_interrupted_sink(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("INDEX_SIGNING_KEY", "k" * 48)
    get_settings.cache_clear()
    try:
        session_id = str(uuid.uuid4())
        stale_id, ready_id = str(uuid.uuid4()), str(uuid.uuid4())
        ready = _stale_doc(ready_id)
        ready.filename = "ready.pdf"
        ready.status = DocumentStatus.READY
        ready.updated_at = OLD  # ready docs never expire regardless of age
        document_service._save_registry(session_id, [_stale_doc(stale_id), ready])

        sink: list = []
        ready_map, _everything = _load_ready(
            {session_id: {stale_id, ready_id}},
            user_id=None,
            artifact_store=LocalArtifactStore(),
            expired_sink=sink,
        )
        assert [doc.document_id for _sid, doc in sink] == [stale_id]
        assert sink[0][0] == session_id
        assert sink[0][1].error_code == "PROCESSING_INTERRUPTED"
        assert ready_id in ready_map and stale_id not in ready_map
    finally:
        get_settings.cache_clear()


# --------------------------------------------------------------------------- PostgreSQL (fake pool)
class _Cursor:
    async def fetchone(self):
        return None

    async def fetchall(self):
        return []


class _FakeConnection:
    def __init__(self):
        self.statements: list[tuple[str, tuple]] = []
        self.row_factory = None

    async def execute(self, sql, params=None):
        self.statements.append((sql, params))
        return _Cursor()


class _FakePool:
    def __init__(self, connection):
        self._connection = connection

    def connection(self, **_kwargs):
        connection = self._connection

        class _Manager:
            async def __aenter__(self):
                return connection

            async def __aexit__(self, *exc):
                return False

        return _Manager()


def _postgres_repo(connection):
    repo = PostgresDocumentRepository(
        "postgresql://user:pass@localhost:5432/documind?sslmode=disable",
        "postgresql://user:pass@localhost:5432/documind?sslmode=disable",
    )

    async def fake_pool():
        return _FakePool(connection)

    repo._get_pool = fake_pool
    return repo


def _expired_doc(document_id: str) -> DocumentOut:
    doc = _stale_doc(document_id)
    doc.status = DocumentStatus.FAILED
    doc.error_code = "PROCESSING_INTERRUPTED"
    doc.error = "Processing was interrupted (the server may have restarted). Please upload again."
    doc.updated_at = "2026-12-10T01:02:03+00:00"
    return doc


def test_sync_writes_interrupted_metadata_for_authenticated_owner():
    connection = _FakeConnection()
    repo = _postgres_repo(connection)
    session_id, user_id, document_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    asyncio.run(
        document_service.sync_interrupted_documents(
            repo, [(session_id, _expired_doc(document_id))], user_id=user_id
        )
    )
    assert len(connection.statements) == 1
    sql, params = connection.statements[0]
    assert "UPDATE documents SET status = %s, error_code = %s, error = %s" in sql
    assert "session_id = %s AND user_id = %s" in sql
    assert params[0] == "failed"
    assert params[1] == "PROCESSING_INTERRUPTED"
    assert params[2].startswith("Processing was interrupted")
    assert params[3] is None and params[4] is None  # page/chunk counts untouched
    assert params[5] == datetime(2026, 12, 10, 1, 2, 3, tzinfo=timezone.utc)
    assert params[6:] == (document_id, session_id, user_id)


def test_sync_uses_is_null_owner_clause_for_anonymous_records():
    connection = _FakeConnection()
    repo = _postgres_repo(connection)
    session_id, document_id = str(uuid.uuid4()), str(uuid.uuid4())
    asyncio.run(
        document_service.sync_interrupted_documents(
            repo, [(session_id, _expired_doc(document_id))], user_id=None
        )
    )
    sql, params = connection.statements[0]
    assert "user_id IS NULL" in sql
    assert params[6:] == (document_id, session_id)


def test_sync_best_effort_swallows_repository_errors():
    class _ExplodingRepo:
        async def update_status(self, *args, **kwargs):
            raise RuntimeError("database is down")

    doc = _expired_doc(str(uuid.uuid4()))
    # Strict mode propagates...
    with pytest.raises(RuntimeError):
        asyncio.run(
            document_service.sync_interrupted_documents(
                _ExplodingRepo(), [(str(uuid.uuid4()), doc)], user_id="u"
            )
        )
    # ...best-effort mode (chat/upload paths) does not lose the caller's outcome.
    asyncio.run(
        document_service.sync_interrupted_documents(
            _ExplodingRepo(), [(str(uuid.uuid4()), doc)], user_id="u", best_effort=True
        )
    )
