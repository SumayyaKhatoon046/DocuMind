"""Per-session FAISS index + chunk metadata, saved to disk and signed.

Design:
  * One index per session (own folder), so sessions are fully isolated.
  * IndexIDMap2(IndexFlatIP): each vector gets our own integer ID, which lets us DELETE one
    document's vectors with remove_ids() instead of rebuilding. Vectors are unit length, so
    inner product = cosine similarity (used for search in Phase 3).
  * index.faiss is written with faiss.write_index. Chunk text/metadata is plain JSON.
    No Python object serialization is used anywhere, so loading a file can never run code.
  * Both files are signed with the existing INDEX_SIGNING_KEY helpers. A file whose signature
    fails is NEVER loaded (INDEX_INTEGRITY_FAILED).
  * On load we also check that index and JSON agree (same dimension, same vector count,
    same session), so a validly signed file copied from elsewhere is still refused.
  * Writes happen under the session lock and are atomic.

Phase 3 adds `load_for_search` and `search` (below): read-only lookups that go through the same
verified `load_store` path, so the signature check can never be skipped.
"""
import json
import logging
from dataclasses import dataclass

import faiss
import numpy as np
from pydantic import BaseModel, ValidationError

from app.config import get_settings
from app.errors import AppError
from app.schemas import Chunk
from app.security.signed_io import read_signed, verified_path, write_signed, write_signed_via
from app.services.locks import session_lock
from app.services.paths import chunks_path, index_path
from app.utils.atomic import json_bytes

logger = logging.getLogger("documind")

STORE_VERSION = 1


class StoredChunk(Chunk):
    vector_id: int  # the ID of this chunk's vector inside the FAISS index


class ChunkFile(BaseModel):
    version: int
    session_id: str
    dimension: int
    embedding_model: str
    next_id: int
    chunks: list[StoredChunk]


@dataclass
class LoadedStore:
    index: faiss.Index
    meta: ChunkFile


def _corrupt(detail: str) -> AppError:
    logger.error("Index consistency check failed: %s", detail)
    return AppError(
        500,
        "INDEX_INTEGRITY_FAILED",
        "Your saved index failed its integrity check, so it was not loaded. "
        "Please delete and re-upload your documents.",
    )


def _new_index(dimension: int) -> faiss.Index:
    return faiss.IndexIDMap2(faiss.IndexFlatIP(dimension))


def load_store(session_id: str) -> LoadedStore | None:
    """Load and verify this session's index. Returns None if nothing has been saved yet."""
    ipath, cpath = index_path(session_id), chunks_path(session_id)
    if not ipath.exists() and not cpath.exists():
        return None
    if not (ipath.exists() and cpath.exists()):
        raise _corrupt("one of the two index files is missing")

    # Signature first: we do not even parse a file that fails verification.
    try:
        meta = ChunkFile.model_validate(json.loads(read_signed(cpath)))
        index = faiss.read_index(str(verified_path(ipath)))
    except AppError:
        raise
    except (ValidationError, ValueError, RuntimeError):
        raise _corrupt("could not parse saved files") from None

    if meta.version != STORE_VERSION or meta.session_id != session_id:
        raise _corrupt("metadata belongs to a different session or version")
    ids = [c.vector_id for c in meta.chunks]
    if index.d != meta.dimension or index.ntotal != len(ids) or len(set(ids)) != len(ids):
        raise _corrupt("index and metadata do not match")
    return LoadedStore(index=index, meta=meta)


def _save_store(session_id: str, store: LoadedStore) -> None:
    # Index first, metadata second. If we crash in between, the count check on the next load
    # notices the mismatch and asks the user to re-upload, instead of silently misbehaving.
    write_signed_via(index_path(session_id), lambda tmp: faiss.write_index(store.index, str(tmp)))
    write_signed(chunks_path(session_id), json_bytes(store.meta.model_dump(mode="json")))


def add_chunks(session_id: str, chunks: list[Chunk], vectors: np.ndarray) -> None:
    """Add one document's chunks + vectors, then save. Dimension is validated."""
    settings = get_settings()
    if vectors.ndim != 2 or vectors.shape[0] != len(chunks):
        raise ValueError("vectors must be a 2-D array with one row per chunk")
    dimension = settings.embedding_dimensions
    if vectors.shape[1] != dimension:
        raise AppError(
            500,
            "EMBEDDING_DIMENSION_MISMATCH",
            f"Vectors have {vectors.shape[1]} dimensions but EMBEDDING_DIMENSIONS is {dimension}.",
        )
    with session_lock(session_id):
        store = load_store(session_id)
        if store is None:
            store = LoadedStore(
                index=_new_index(dimension),
                meta=ChunkFile(
                    version=STORE_VERSION,
                    session_id=session_id,
                    dimension=dimension,
                    embedding_model=settings.gemini_embedding_model,
                    next_id=0,
                    chunks=[],
                ),
            )
        elif store.meta.dimension != dimension:
            raise AppError(
                500,
                "EMBEDDING_DIMENSION_MISMATCH",
                "Your saved index uses a different embedding size than the current settings. "
                "Please delete and re-upload your documents.",
            )
        ids = np.arange(store.meta.next_id, store.meta.next_id + len(chunks), dtype=np.int64)
        store.index.add_with_ids(np.ascontiguousarray(vectors, dtype=np.float32), ids)
        store.meta.chunks.extend(
            StoredChunk(**c.model_dump(), vector_id=int(i)) for c, i in zip(chunks, ids)
        )
        store.meta.next_id += len(chunks)
        _save_store(session_id, store)


def remove_document(session_id: str, document_id: str) -> int:
    """Delete every vector and chunk of one document. Returns how many chunks were removed."""
    with session_lock(session_id):
        store = load_store(session_id)
        if store is None:
            return 0
        doomed = [c.vector_id for c in store.meta.chunks if c.document_id == document_id]
        if not doomed:
            return 0
        store.index.remove_ids(np.array(doomed, dtype=np.int64))
        store.meta.chunks = [c for c in store.meta.chunks if c.document_id != document_id]
        _save_store(session_id, store)
        return len(doomed)


def assert_document_absent(
    session_id: str,
    document_id: str,
    removed_vector_ids: set[int] | None = None,
) -> None:
    """Verify a deleted document leaves no chunks or vectors in the signed store.

    Checks three independent invariants: no metadata chunk references the document,
    ``index.ntotal`` equals the metadata chunk count, and (when the pre-delete IDs are
    known) none of them survive in the FAISS ID map. Raises AppError on any failure.
    """
    with session_lock(session_id):
        store = load_store(session_id)
        if store is None:
            return
        if any(chunk.document_id == document_id for chunk in store.meta.chunks):
            raise AppError(
                503,
                "SCOPE_INCONSISTENT",
                "The saved index still references the deleted document.",
            )
        if store.index.ntotal != len(store.meta.chunks):
            raise AppError(
                500,
                "INDEX_INTEGRITY_FAILED",
                "The saved index and metadata do not match.",
            )
        if removed_vector_ids:
            id_map = getattr(store.index, "id_map", None)
            if id_map is None:
                raise AppError(
                    500,
                    "INDEX_INTEGRITY_FAILED",
                    "The saved index does not expose its vector IDs.",
                )
            if hasattr(id_map, "at") and hasattr(id_map, "size"):
                # FAISS exposes the ID map as a SWIG Int64Vector (not iterable).
                present = {int(id_map.at(index)) for index in range(id_map.size())}
            else:
                present = {
                    int(value) for value in np.asarray(id_map, dtype=np.int64).tolist()
                }
            stale = present & {int(value) for value in removed_vector_ids}
            if stale:
                raise AppError(
                    503,
                    "SCOPE_INCONSISTENT",
                    "The saved index still contains vectors for the deleted document.",
                )


def list_chunks(session_id: str, document_id: str | None = None) -> list[StoredChunk]:
    """Read back saved chunks (used by tests and later phases)."""
    store = load_store(session_id)
    if store is None:
        return []
    return [c for c in store.meta.chunks if document_id in (None, c.document_id)]


# --------------------------------------------------------------------------- Phase 3: search
def load_for_search(session_id: str) -> LoadedStore | None:
    """Load + verify the session's index while holding the session lock.

    The lock guarantees we never read the index file and the metadata file in the middle of an
    upload writing them (they are saved one after the other). The returned object is an
    in-memory copy, so the actual search can run after the lock is released.
    """
    with session_lock(session_id):
        return load_store(session_id)


def search(store: LoadedStore, query_vector: np.ndarray, k: int) -> list[tuple[StoredChunk, float]]:
    """Return up to k (chunk, score) pairs, best first.

    The index is IndexFlatIP over unit-length vectors, so score = cosine similarity
    (1.0 = same direction, 0 = unrelated, negative = opposite). FAISS reports -1 for "no
    result" slots; those are skipped. Pure and read-only.
    """
    if store.index.ntotal == 0 or k <= 0:
        return []
    query = np.ascontiguousarray(query_vector, dtype=np.float32).reshape(1, -1)
    if query.shape[1] != store.index.d:
        raise AppError(
            500,
            "EMBEDDING_DIMENSION_MISMATCH",
            "Your saved index uses a different embedding size than the current settings. "
            "Please delete and re-upload your documents.",
        )
    scores, ids = store.index.search(query, min(k, store.index.ntotal))
    by_vector_id = {c.vector_id: c for c in store.meta.chunks}
    results: list[tuple[StoredChunk, float]] = []
    for score, vector_id in zip(scores[0], ids[0], strict=True):
        chunk = by_vector_id.get(int(vector_id))
        if int(vector_id) >= 0 and chunk is not None:
            results.append((chunk, float(score)))
    return results
