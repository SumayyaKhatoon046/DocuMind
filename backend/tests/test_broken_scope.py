"""Group D hardening: a BROKEN scope never silently returns to normal operation.

Existing deletion tests already assert that each failure path marks the scope BROKEN;
these tests cover the remaining gaps: permanence, concurrent lease holders, upload/chat
rejection, background processing and rollback behavior.
"""
import asyncio
import uuid

import pytest

from app.config import get_settings
from app.errors import AppError
from app.schemas import DocumentOut, DocumentStatus
from app.services import documents as document_service
from app.services.document_repo import MemoryDocumentRepository
from app.services.documents import _load_registry, _save_registry
from app.services.locks import get_scope_gate
from app.services.paths import uploads_dir
from app.storage.artifacts import LocalArtifactStore
from tests.helpers import PDF_MIME, make_pdf

PDF = make_pdf(["Broken scope policy document. " * 5])


@pytest.fixture(autouse=True)
def _clear_settings():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _upload(client, headers):
    return client.post(
        "/documents/upload", headers=headers, files=[("files", ("a.pdf", PDF, PDF_MIME))]
    )


def _assert_broken_rejections(gate):
    with pytest.raises(AppError) as activity_exc:
        gate.acquire_activity()
    assert activity_exc.value.status_code == 503
    assert activity_exc.value.code == "SCOPE_INCONSISTENT"

    with pytest.raises(AppError) as intent_exc:
        gate.register_deletion_intent()
    assert intent_exc.value.code == "SCOPE_INCONSISTENT"


def test_broken_is_permanent_within_the_process():
    session_id = str(uuid.uuid4())
    gate = get_scope_gate(session_id)
    gate.mark_broken()

    for _ in range(3):
        _assert_broken_rejections(gate)

    # Same gate instance: nothing replaces a BROKEN scope with a fresh one.
    assert get_scope_gate(session_id) is gate
    assert gate.is_broken() is True
    # Marking it again (idempotent) never clears it either.
    gate.mark_broken()
    assert gate.is_broken() is True


def test_existing_lease_holder_cannot_reenter_after_broken_but_can_release():
    gate = get_scope_gate(str(uuid.uuid4()))
    gate.acquire_activity()
    try:
        gate.mark_broken()
        with pytest.raises(AppError) as exc:
            gate.acquire_activity()
        assert exc.value.code == "SCOPE_INCONSISTENT"
    finally:
        gate.release_activity()  # must always be possible

    assert gate.reader_count == 0
    assert gate.is_broken() is True
    _assert_broken_rejections(gate)


def test_upload_and_chat_reject_a_broken_scope(make_api, new_session):
    client = make_api()
    session_id, headers = new_session()
    get_scope_gate(session_id).mark_broken()

    upload = _upload(client, headers)
    assert upload.status_code == 503
    assert upload.json()["error"]["code"] == "SCOPE_INCONSISTENT"

    chat = client.post(
        "/chat", headers=headers, json={"question": "What is in the document?"}
    )
    assert chat.status_code == 503
    assert chat.json()["error"]["code"] == "SCOPE_INCONSISTENT"
    assert get_scope_gate(session_id).is_broken() is True


def test_background_processing_does_not_mutate_or_clear_a_broken_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("INDEX_SIGNING_KEY", "k" * 48)
    get_settings.cache_clear()
    session_id, document_id = str(uuid.uuid4()), str(uuid.uuid4())
    _save_registry(
        session_id,
        [
            DocumentOut(
                document_id=document_id,
                filename="a.pdf",
                file_type="pdf",
                size_bytes=9,
                status=DocumentStatus.UPLOADED,
                created_at="2026-01-01T00:00:00+00:00",
                updated_at="2026-01-01T00:00:00+00:00",
            )
        ],
    )
    gate = get_scope_gate(session_id)
    gate.mark_broken()

    asyncio.run(document_service.process_document(session_id, document_id))

    assert gate.is_broken() is True
    assert _load_registry(session_id)[0].status == DocumentStatus.UPLOADED


def test_upload_rollback_under_broken_scope_removes_only_local_files(
    make_api, new_session, monkeypatch
):
    from fastapi.testclient import TestClient

    client = make_api()
    session_id, headers = new_session()
    repo = MemoryDocumentRepository()
    client.app.state.document_repository = repo
    gate = get_scope_gate(session_id)

    async def broken_create(record):
        gate.mark_broken()
        raise RuntimeError("database write failed")

    monkeypatch.setattr(repo, "create", broken_create)
    safe = TestClient(client.app, raise_server_exceptions=False)
    response = safe.post(
        "/documents/upload",
        headers=headers,
        files=[("files", ("a.pdf", PDF, PDF_MIME))],
    )

    assert response.status_code == 500
    assert gate.is_broken() is True
    # The local temporary upload is cleaned up even though the scope is BROKEN.
    assert not uploads_dir(session_id).exists() or not any(uploads_dir(session_id).iterdir())
