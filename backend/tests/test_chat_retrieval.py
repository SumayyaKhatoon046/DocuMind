"""embed_query, vector_store.search, the per-path body limit and the new settings."""
import sys
import types

import numpy as np
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import Settings, get_settings
from app.errors import AppError, register_error_handlers
from app.rag import embeddings, vector_store
from app.rag.embeddings import EmbeddingError, EmbeddingHTTPError
from app.schemas import Chunk
from app.security.body_limit import BodySizeLimitMiddleware

DIM = 4


@pytest.fixture
def emb(make_client, monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key-not-real")
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", str(DIM))
    monkeypatch.setenv("QUERY_EMBEDDING_MAX_RETRIES", "1")
    monkeypatch.setenv("EMBEDDING_MAX_RETRIES", "5")
    make_client()
    sleeps = []
    monkeypatch.setattr(embeddings.time, "sleep", sleeps.append)
    return sleeps


# ------------------------------------------------------------------ embed_query
def test_embed_query_returns_one_normalized_row(emb, monkeypatch):
    monkeypatch.setattr(embeddings, "_call_gemini_query", lambda b: [[3.0, 4.0, 0.0, 0.0]])
    v = embeddings.embed_query("hello")
    assert v.shape == (1, DIM) and v.dtype == np.float32
    assert np.allclose(v, [[0.6, 0.8, 0, 0]], atol=1e-6)


def test_embed_query_uses_fewer_retries_than_indexing(emb, monkeypatch):
    calls = []

    def always_503(b):
        calls.append(1)
        raise EmbeddingHTTPError(503)

    monkeypatch.setattr(embeddings, "_call_gemini_query", always_503)
    with pytest.raises(EmbeddingError) as e:
        embeddings.embed_query("hello")
    assert e.value.code == "EMBEDDING_SERVICE_ERROR" and len(calls) == 2  # 1 try + 1 retry (not 6)


def test_embed_query_rejects_bad_responses(emb, monkeypatch):
    monkeypatch.setattr(embeddings, "_call_gemini_query", lambda b: [[0.0] * DIM])
    with pytest.raises(EmbeddingError) as e:
        embeddings.embed_query("x")
    assert e.value.code == "EMBEDDING_BAD_RESPONSE"
    monkeypatch.setattr(embeddings, "_call_gemini_query", lambda b: [[1.0, 2.0]])
    with pytest.raises(EmbeddingError):
        embeddings.embed_query("x")


def _install_sdk(monkeypatch):
    seen = {}

    class HttpOptions:
        def __init__(self, timeout):
            seen["timeout"] = timeout

    class Config:
        def __init__(self, **kw):
            seen.setdefault("configs", []).append(kw)

    class Models:
        def embed_content(self, model, contents, config):
            seen["model"] = model
            return types.SimpleNamespace(embeddings=[types.SimpleNamespace(values=[1.0, 0, 0, 0]) for _ in contents])

    class Client:
        def __init__(self, api_key, http_options=None):
            self.models = Models()

    genai = types.ModuleType("google.genai")
    genai.Client = Client
    genai.errors = types.SimpleNamespace(APIError=type("APIError", (Exception,), {}))
    genai.types = types.SimpleNamespace(EmbedContentConfig=Config, HttpOptions=HttpOptions)
    google = types.ModuleType("google")
    google.genai = genai
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.genai", genai)
    return seen


def test_query_and_documents_share_model_and_dimension_but_not_task_type(emb, monkeypatch):
    seen = _install_sdk(monkeypatch)
    monkeypatch.setenv("QUERY_EMBEDDING_TIMEOUT_SECONDS", "9")
    get_settings.cache_clear()
    embeddings.embed_documents(["a chunk"])
    embeddings.embed_query("a question")
    doc_cfg, query_cfg = seen["configs"]
    assert doc_cfg == {"task_type": "RETRIEVAL_DOCUMENT", "output_dimensionality": DIM}
    assert query_cfg == {"task_type": "RETRIEVAL_QUERY", "output_dimensionality": DIM}
    assert seen["model"] == get_settings().gemini_embedding_model
    assert seen["timeout"] == 9000  # only the question call sets a timeout


# ------------------------------------------------------------------ vector_store.search
@pytest.fixture
def store(make_client, monkeypatch, new_session):
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", str(DIM))
    make_client()
    sid = new_session()[0]
    chunks = [Chunk(document_id="d1", filename="a.pdf", page_number=i + 1, chunk_index=i,
                    char_count=3, text=f"t{i}") for i in range(4)]
    vectors = np.eye(4, dtype=np.float32)  # four perfectly different directions
    vector_store.add_chunks(sid, chunks, vectors)
    return sid, vectors


def test_search_orders_by_similarity(store):
    sid, vectors = store
    loaded = vector_store.load_for_search(sid)
    query = (vectors[2] * 0.9 + vectors[0] * 0.1)
    query = query / np.linalg.norm(query)
    hits = vector_store.search(loaded, query, 3)
    assert [c.text for c, _ in hits[:2]] == ["t2", "t0"]
    assert hits[0][1] > hits[1][1] >= hits[2][1]
    assert hits[0][0].page_number == 3


def test_search_k_larger_than_index_and_empty_cases(store):
    sid, vectors = store
    loaded = vector_store.load_for_search(sid)
    assert len(vector_store.search(loaded, vectors[0], 50)) == 4
    assert vector_store.search(loaded, vectors[0], 0) == []


def test_search_wrong_dimension_is_refused(store):
    sid, _ = store
    loaded = vector_store.load_for_search(sid)
    with pytest.raises(AppError) as e:
        vector_store.search(loaded, np.ones((1, DIM + 1), dtype=np.float32), 2)
    assert e.value.code == "EMBEDDING_DIMENSION_MISMATCH"


def test_load_for_search_without_index_is_none(make_client, new_session):
    make_client()
    assert vector_store.load_for_search(new_session()[0]) is None


def test_deleted_documents_vectors_are_not_searchable(store):
    sid, vectors = store
    vector_store.remove_document(sid, "d1")
    loaded = vector_store.load_for_search(sid)
    assert vector_store.search(loaded, vectors[0], 5) == []


# ------------------------------------------------------------------ body limit + settings
def test_path_limit_applies_only_to_that_path():
    app = FastAPI()
    register_error_handlers(app)
    app.add_middleware(BodySizeLimitMiddleware, max_body_bytes=1000, path_limits={"/small": 50})

    @app.post("/small")
    async def small(request: Request):
        return {"n": len(await request.body())}

    @app.post("/big")
    async def big(request: Request):
        return {"n": len(await request.body())}

    c = TestClient(app)
    assert c.post("/small", content=b"x" * 40).status_code == 200
    r = c.post("/small", content=b"x" * 60)
    assert r.status_code == 413 and r.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"
    assert "request" in r.json()["error"]["message"]
    assert c.post("/big", content=b"x" * 900).status_code == 200  # Phase 2 limit unchanged
    streamed = c.post("/small", content=iter([b"x" * 30, b"y" * 30]))
    assert streamed.status_code == 413 and "request" in streamed.json()["error"]["message"]


@pytest.mark.parametrize("env", [{"top_k": 0}, {"top_k": 21}, {"min_relevance_score": 1.5},
                                  {"max_question_length": 0}, {"generation_timeout_seconds": 0},
                                  {"max_output_tokens": 1}])
def test_bad_chat_settings_are_rejected(env):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **env)


def test_chat_setting_defaults():
    s = Settings(_env_file=None)
    assert (s.top_k, s.max_question_length, s.gemini_text_model) == (5, 1000, "gemini-3.8-flash")
