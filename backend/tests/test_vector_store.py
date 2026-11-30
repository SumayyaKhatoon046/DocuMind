import shutil

import numpy as np
import pytest

from app.errors import AppError
from app.rag import vector_store
from app.schemas import Chunk
from app.services.paths import chunks_path, index_path, session_dir
from tests.conftest import fake_vectors

DIM = 4


@pytest.fixture
def store(make_client, monkeypatch, new_session):
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", str(DIM))
    make_client()
    return new_session()[0]


def _chunks(doc_id, n, text="hello"):
    return [
        Chunk(document_id=doc_id, filename=f"{doc_id}.pdf", page_number=1, chunk_index=i,
              char_count=len(f"{text} {i}"), text=f"{text} {i}")
        for i in range(n)
    ]


def _add(sid, doc_id, n, text="hello"):
    chunks = _chunks(doc_id, n, text)
    vectors = fake_vectors([c.text for c in chunks], DIM)
    vector_store.add_chunks(sid, chunks, vectors)
    return vectors


def test_add_then_persist_and_reload(store):
    _add(store, "doc-a", 3)
    assert index_path(store).exists() and chunks_path(store).exists()
    assert (index_path(store).parent / "index.faiss.sig").exists()
    assert (chunks_path(store).parent / "chunks.json.sig").exists()
    loaded = vector_store.load_store(store)  # a fresh load from disk
    assert loaded.index.ntotal == 3 and loaded.index.d == DIM
    assert [c.chunk_index for c in loaded.meta.chunks] == [0, 1, 2]
    assert loaded.meta.chunks[0].text == "hello 0" and loaded.meta.chunks[0].document_id == "doc-a"


def test_second_document_gets_new_vector_ids(store):
    _add(store, "doc-a", 2)
    _add(store, "doc-b", 2)
    ids = [c.vector_id for c in vector_store.list_chunks(store)]
    assert ids == [0, 1, 2, 3]


def test_delete_one_document_keeps_the_other(store):
    va = _add(store, "doc-a", 2, "alpha")
    vb = _add(store, "doc-b", 3, "beta")
    assert vector_store.remove_document(store, "doc-a") == 2
    loaded = vector_store.load_store(store)
    assert loaded.index.ntotal == 3
    assert {c.document_id for c in loaded.meta.chunks} == {"doc-b"}
    # doc-b's vectors are still there, untouched
    first_b = loaded.meta.chunks[0].vector_id
    assert np.allclose(loaded.index.reconstruct(first_b), vb[0], atol=1e-6)
    assert vector_store.remove_document(store, "doc-a") == 0  # already gone


def test_delete_last_document_leaves_valid_empty_index(store):
    _add(store, "doc-a", 2)
    vector_store.remove_document(store, "doc-a")
    assert vector_store.load_store(store).index.ntotal == 0


def test_nothing_saved_yet(store):
    assert vector_store.load_store(store) is None
    assert vector_store.list_chunks(store) == []
    assert vector_store.remove_document(store, "x") == 0


def test_wrong_dimension_is_rejected(store):
    chunks = _chunks("d", 2)
    with pytest.raises(AppError) as e:
        vector_store.add_chunks(store, chunks, fake_vectors(["a", "b"], DIM + 1))
    assert e.value.code == "EMBEDDING_DIMENSION_MISMATCH"
    assert vector_store.load_store(store) is None  # nothing half-written


def test_changed_dimension_setting_after_save_is_detected(store, monkeypatch, make_client):
    _add(store, "doc-a", 1)
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", "6")
    make_client()
    with pytest.raises(AppError) as e:
        vector_store.add_chunks(store, _chunks("d", 1), fake_vectors(["a"], 6))
    assert e.value.code == "EMBEDDING_DIMENSION_MISMATCH"


@pytest.mark.parametrize("victim", ["chunks", "index"])
def test_tampered_file_is_rejected(store, victim):
    _add(store, "doc-a", 2)
    path = chunks_path(store) if victim == "chunks" else index_path(store)
    path.write_bytes(path.read_bytes() + b" ")  # any change breaks the signature
    with pytest.raises(AppError) as e:
        vector_store.load_store(store)
    assert e.value.code == "INDEX_INTEGRITY_FAILED" and e.value.status_code == 500


def test_edited_chunk_text_is_rejected(store):
    _add(store, "doc-a", 1, "original")
    chunks_path(store).write_text(chunks_path(store).read_text().replace("original", "injected"))
    with pytest.raises(AppError) as e:
        vector_store.list_chunks(store)
    assert e.value.code == "INDEX_INTEGRITY_FAILED"


def test_missing_signature_is_rejected(store):
    _add(store, "doc-a", 1)
    (chunks_path(store).parent / "chunks.json.sig").unlink()
    with pytest.raises(AppError) as e:
        vector_store.load_store(store)
    assert e.value.code == "INDEX_INTEGRITY_FAILED"


def test_one_missing_file_is_rejected(store):
    _add(store, "doc-a", 1)
    index_path(store).unlink()
    with pytest.raises(AppError):
        vector_store.load_store(store)


def test_sessions_are_isolated(store, new_session):
    other = new_session()[0]
    _add(store, "doc-a", 2)
    assert vector_store.load_store(other) is None
    _add(other, "doc-z", 1)
    assert {c.document_id for c in vector_store.list_chunks(store)} == {"doc-a"}
    assert {c.document_id for c in vector_store.list_chunks(other)} == {"doc-z"}
    assert session_dir(store) != session_dir(other)


def test_validly_signed_files_copied_into_another_session_are_refused(store, new_session):
    other = new_session()[0]
    _add(store, "doc-a", 2)
    shutil.copytree(session_dir(store), session_dir(other))  # signatures are still valid...
    with pytest.raises(AppError) as e:
        vector_store.load_store(other)  # ...but the metadata says it belongs to another session
    assert e.value.code == "INDEX_INTEGRITY_FAILED"
