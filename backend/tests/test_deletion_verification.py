"""Focused tests for Group B Batch 2: registry/vector verification and deletion integration."""
import asyncio
import uuid

import faiss
import numpy as np
import pytest

from app.config import get_settings
from app.errors import AppError
from app.rag import vector_store
from app.schemas import Chunk, DocumentOut, DocumentStatus
from app.services import documents as document_service
from app.services.deletion import delete_owned_document
from app.services.document_repo import DocumentRecord, MemoryDocumentRepository
from app.services.documents import _save_registry
from app.services.locks import get_scope_gate
from app.services.paths import registry_path, upload_path
from app.storage.artifacts import LocalArtifactStore
from app.storage.keys import object_key

USER = str(uuid.uuid4())
DIM = 4


@pytest.fixture(autouse=True)
def _settings(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("INDEX_SIGNING_KEY", "k" * 48)
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", str(DIM))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _ids():
    return str(uuid.uuid4()), str(uuid.uuid4())


def _doc(document_id: str) -> DocumentOut:
    return DocumentOut(
        document_id=document_id,
        filename="a.pdf",
        file_type="pdf",
        size_bytes=9,
        status=DocumentStatus.READY,
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
    )


def _registry(session_id: str, document_ids: list[str]) -> None:
    _save_registry(session_id, [_doc(document_id) for document_id in document_ids])


def _upload(session_id: str, document_id: str) -> None:
    path = upload_path(session_id, document_id, "pdf")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"%PDF-fake")


def _chunk(document_id: str, *, vector_id: int) -> vector_store.StoredChunk:
    return vector_store.StoredChunk(
        document_id=document_id,
        filename="a.pdf",
        page_number=1,
        chunk_index=0,
        char_count=5,
        text="hello",
        vector_id=vector_id,
    )


def _vectors(session_id: str, document_id: str) -> None:
    chunk = Chunk(
        document_id=document_id,
        filename="a.pdf",
        page_number=1,
        chunk_index=0,
        char_count=5,
        text="hello",
    )
    vector_store.add_chunks(session_id, [chunk], np.ones((1, DIM), dtype=np.float32))


def _repo(session_id: str, document_id: str) -> MemoryDocumentRepository:
    repo = MemoryDocumentRepository()
    repo.seed(
        DocumentRecord(
            document_id=document_id,
            session_id=session_id,
            user_id=USER,
            filename="a.pdf",
            file_type="pdf",
            size_bytes=9,
            object_key=object_key(USER, document_id, "upload.pdf"),
            status="ready",
            created_at="2026-01-01T00:00:00+00:00",
        )
    )
    return repo


def _deletable_session():
    session_id, document_id = _ids()
    _registry(session_id, [document_id])
    _upload(session_id, document_id)
    _vectors(session_id, document_id)
    return session_id, document_id, _repo(session_id, document_id), LocalArtifactStore()


# --------------------------------------------------------------------------- Task 4: registry


def test_inspect_registry_missing_file_raises():
    session_id, document_id = _ids()

    with pytest.raises(AppError) as exc:
        document_service.inspect_registry_document(session_id, document_id)

    assert exc.value.status_code == 503
    assert exc.value.code == "SCOPE_INCONSISTENT"
    assert not registry_path(session_id).exists()


def test_inspect_registry_missing_entry_returns_none():
    session_id, document_id = _ids()
    _registry(session_id, [document_id])

    assert (
        document_service.inspect_registry_document(session_id, str(uuid.uuid4())) is None
    )


def test_inspect_registry_corrupt_signature_raises():
    session_id, document_id = _ids()
    _registry(session_id, [document_id])
    registry_path(session_id).write_bytes(b"tampered after signing")

    with pytest.raises(AppError) as exc:
        document_service.inspect_registry_document(session_id, document_id)

    assert exc.value.code == "INDEX_INTEGRITY_FAILED"


def test_verify_document_absent_passes_for_missing_entry():
    session_id, document_id = _ids()
    _registry(session_id, [])

    document_service.verify_document_absent(session_id, document_id)


def test_verify_document_absent_rejects_present_entry():
    session_id, document_id = _ids()
    _registry(session_id, [document_id])

    with pytest.raises(AppError) as exc:
        document_service.verify_document_absent(session_id, document_id)

    assert exc.value.status_code == 503
    assert exc.value.code == "SCOPE_INCONSISTENT"


# --------------------------------------------------------------------------- Task 5: vector store


def test_assert_document_absent_passes_after_removal():
    session_id, document_id = _ids()
    _vectors(session_id, document_id)
    removed = {
        chunk.vector_id for chunk in vector_store.list_chunks(session_id, document_id)
    }
    vector_store.remove_document(session_id, document_id)

    vector_store.assert_document_absent(session_id, document_id, removed)


def test_assert_document_absent_rejects_remaining_chunks():
    session_id, document_id = _ids()
    _vectors(session_id, document_id)

    with pytest.raises(AppError) as exc:
        vector_store.assert_document_absent(session_id, document_id)

    assert exc.value.status_code == 503
    assert exc.value.code == "SCOPE_INCONSISTENT"


def test_assert_document_absent_rejects_stale_vector_ids():
    session_id, document_id, other = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    # Metadata claims vector 5 for another document, but the ID map really holds vector 7.
    index = faiss.IndexIDMap2(faiss.IndexFlatIP(DIM))
    index.add_with_ids(np.ones((1, DIM), dtype=np.float32), np.array([7], dtype=np.int64))
    meta = vector_store.ChunkFile(
        version=vector_store.STORE_VERSION,
        session_id=session_id,
        dimension=DIM,
        embedding_model="m",
        next_id=6,
        chunks=[_chunk(other, vector_id=5)],
    )
    vector_store._save_store(
        session_id, vector_store.LoadedStore(index=index, meta=meta)
    )

    with pytest.raises(AppError) as exc:
        vector_store.assert_document_absent(session_id, document_id, {7})

    assert exc.value.status_code == 503
    assert exc.value.code == "SCOPE_INCONSISTENT"


def test_assert_document_absent_rejects_inconsistent_metadata():
    session_id, document_id = _ids()
    index = faiss.IndexIDMap2(faiss.IndexFlatIP(DIM))
    index.add_with_ids(np.ones((1, DIM), dtype=np.float32), np.array([0], dtype=np.int64))
    meta = vector_store.ChunkFile(
        version=vector_store.STORE_VERSION,
        session_id=session_id,
        dimension=DIM,
        embedding_model="m",
        next_id=2,
        chunks=[_chunk(document_id, vector_id=0), _chunk(document_id, vector_id=1)],
    )
    vector_store._save_store(
        session_id, vector_store.LoadedStore(index=index, meta=meta)
    )

    with pytest.raises(AppError) as exc:
        vector_store.assert_document_absent(session_id, document_id)

    assert exc.value.code == "INDEX_INTEGRITY_FAILED"


# --------------------------------------------------------------------------- Task 6: integration


def test_deletion_runs_registry_and_vector_verification():
    session_id, document_id, repo, store = _deletable_session()

    assert (
        asyncio.run(delete_owned_document(session_id, document_id, USER, repo, store))
        == document_id
    )

    assert document_service.inspect_registry_document(session_id, document_id) is None
    vector_store.assert_document_absent(session_id, document_id, {0})
    assert get_scope_gate(session_id).is_broken() is False
    assert asyncio.run(repo.get(session_id, document_id, USER)) is None


def test_pre_db_verification_failure_is_compensated_and_keeps_the_scope_usable(monkeypatch):
    session_id, document_id, repo, store = _deletable_session()

    def always_fail(*args, **kwargs):
        raise AppError(503, "SCOPE_INCONSISTENT", "forced verification failure")

    monkeypatch.setattr(vector_store, "assert_document_absent", always_fail)

    with pytest.raises(AppError) as exc:
        asyncio.run(delete_owned_document(session_id, document_id, USER, repo, store))

    assert exc.value.status_code == 503
    assert exc.value.code == "SCOPE_INCONSISTENT"
    # The DB was not touched, and restore_deletion verified the exact pre-deletion snapshot,
    # so the scope is provably whole and stays usable.
    gate = get_scope_gate(session_id)
    assert gate.is_broken() is False
    assert gate.has_writer is False
    assert asyncio.run(repo.get(session_id, document_id, USER)) is not None
    assert document_service.inspect_registry_document(session_id, document_id) is not None
    assert upload_path(session_id, document_id, "pdf").exists()


def test_post_db_verification_failure_marks_broken_and_never_restores(monkeypatch):
    session_id, document_id, repo, store = _deletable_session()
    original = vector_store.assert_document_absent
    calls = 0

    def fail_after_db(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:  # the pre-DB check still succeeds
            return original(*args, **kwargs)
        raise AppError(503, "SCOPE_INCONSISTENT", "forced post-DB failure")

    monkeypatch.setattr(vector_store, "assert_document_absent", fail_after_db)

    with pytest.raises(AppError) as exc:
        asyncio.run(delete_owned_document(session_id, document_id, USER, repo, store))

    assert calls == 2
    assert exc.value.status_code == 503
    assert exc.value.code == "SCOPE_INCONSISTENT"
    assert get_scope_gate(session_id).is_broken() is True
    # The DB delete committed, so artifacts must NOT be restored.
    assert asyncio.run(repo.get(session_id, document_id, USER)) is None
    assert document_service.inspect_registry_document(session_id, document_id) is None
    assert not upload_path(session_id, document_id, "pdf").exists()
