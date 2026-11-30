"""Gemini is always mocked: no network, no real key."""
import sys
import types

import numpy as np
import pytest

from app.errors import AppError
from app.rag import embeddings
from app.rag.embeddings import EmbeddingError, EmbeddingHTTPError

SECRET = "test-key-not-real"


@pytest.fixture
def emb(make_client, monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", SECRET)
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", "4")
    monkeypatch.setenv("EMBEDDING_BATCH_SIZE", "2")
    monkeypatch.setenv("EMBEDDING_MAX_RETRIES", "2")
    make_client()  # builds the app and clears the settings cache
    sleeps = []
    monkeypatch.setattr(embeddings.time, "sleep", sleeps.append)  # never really wait in tests
    return sleeps


def _ok(batch):
    return [[1.0, 2.0, 3.0, 4.0] for _ in batch]


def test_success_is_batched_and_normalized(emb, monkeypatch):
    calls = []
    monkeypatch.setattr(embeddings, "_call_gemini", lambda b: calls.append(list(b)) or _ok(b))
    out = embeddings.embed_documents(["a", "b", "c", "d", "e"])
    assert [len(c) for c in calls] == [2, 2, 1]  # batch size 2
    assert out.shape == (5, 4) and out.dtype == np.float32
    assert np.allclose(np.linalg.norm(out, axis=1), 1.0, atol=1e-5)


def test_no_texts_gives_empty_array(emb):
    assert embeddings.embed_documents([]).shape == (0, 4)


def test_rate_limit_is_retried_with_growing_backoff(emb, monkeypatch):
    attempts = []

    def flaky(batch):
        attempts.append(1)
        if len(attempts) <= 2:
            raise EmbeddingHTTPError(429)
        return _ok(batch)

    monkeypatch.setattr(embeddings, "_call_gemini", flaky)
    assert embeddings.embed_documents(["a"]).shape == (1, 4)
    assert len(attempts) == 3 and len(emb) == 2
    assert emb[0] < emb[1]  # waited longer the second time (exponential)


def test_rate_limit_after_last_retry_gives_clear_error(emb, monkeypatch):
    attempts = []

    def always_429(batch):
        attempts.append(1)
        raise EmbeddingHTTPError(429)

    monkeypatch.setattr(embeddings, "_call_gemini", always_429)
    with pytest.raises(EmbeddingError) as e:
        embeddings.embed_documents(["a"])
    assert e.value.code == "EMBEDDING_RATE_LIMITED" and "429" in e.value.message
    assert len(attempts) == 3  # first try + 2 retries
    assert SECRET not in e.value.message


@pytest.mark.parametrize("status", [500, 503, None])
def test_server_errors_and_network_errors_are_retried(emb, monkeypatch, status):
    attempts = []

    def fail(batch):
        attempts.append(1)
        raise EmbeddingHTTPError(status)

    monkeypatch.setattr(embeddings, "_call_gemini", fail)
    with pytest.raises(EmbeddingError) as e:
        embeddings.embed_documents(["a"])
    assert e.value.code == "EMBEDDING_SERVICE_ERROR" and len(attempts) == 3


@pytest.mark.parametrize("status,code", [(401, "EMBEDDING_AUTH_FAILED"), (403, "EMBEDDING_AUTH_FAILED"), (404, "EMBEDDING_SERVICE_ERROR")])
def test_client_errors_are_not_retried(emb, monkeypatch, status, code):
    attempts = []

    def fail(batch):
        attempts.append(1)
        raise EmbeddingHTTPError(status)

    monkeypatch.setattr(embeddings, "_call_gemini", fail)
    with pytest.raises(EmbeddingError) as e:
        embeddings.embed_documents(["a"])
    assert e.value.code == code and len(attempts) == 1 and not emb
    assert SECRET not in e.value.message


@pytest.mark.parametrize(
    "bad",
    [
        lambda b: [[1.0, 2.0, 3.0, 4.0]],  # too few vectors
        lambda b: [[1.0, 2.0]] * len(b),  # wrong dimension
        lambda b: [[float("nan")] * 4] * len(b),  # not real numbers
        lambda b: [[0.0] * 4] * len(b),  # zero vector cannot be normalized
        lambda b: [[1.0, 2.0, 3.0, 4.0], [1.0]][: len(b)] if len(b) == 2 else [[1.0]],  # ragged
        lambda b: None,  # nothing at all
        lambda b: "oops",
    ],
)
def test_malformed_response_is_rejected(emb, monkeypatch, bad):
    monkeypatch.setattr(embeddings, "_call_gemini", bad)
    with pytest.raises(EmbeddingError) as e:
        embeddings.embed_documents(["a", "b"])
    assert e.value.code == "EMBEDDING_BAD_RESPONSE"


def test_missing_api_key_is_a_503(make_client, monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "")
    make_client()
    with pytest.raises(AppError) as e:
        embeddings.ensure_configured()
    assert e.value.status_code == 503 and e.value.code == "EMBEDDING_NOT_CONFIGURED"


def test_request_shape_sent_to_the_sdk(emb, monkeypatch):
    """Checks OUR assumptions about the SDK call using a stand-in module (the real SDK is
    not needed). It proves: model name, RETRIEVAL_DOCUMENT, dimension, and the key reach it."""
    seen = {}

    class APIError(Exception):
        code = 429

    class Config:
        def __init__(self, **kw):
            seen["config"] = kw

    class Models:
        def embed_content(self, model, contents, config):
            seen.update(model=model, contents=contents)
            return types.SimpleNamespace(
                embeddings=[types.SimpleNamespace(values=[1.0, 0.0, 0.0, 0.0]) for _ in contents]
            )

    class Client:
        def __init__(self, api_key):
            seen["api_key"] = api_key
            self.models = Models()

    genai = types.ModuleType("google.genai")
    genai.Client = Client
    genai.errors = types.SimpleNamespace(APIError=APIError)
    genai.types = types.SimpleNamespace(EmbedContentConfig=Config)
    google = types.ModuleType("google")
    google.genai = genai
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.genai", genai)

    assert embeddings._call_gemini(["hello"]) == [[1.0, 0.0, 0.0, 0.0]]
    assert seen["model"] == "gemini-embedding-001"
    assert seen["config"] == {"task_type": "RETRIEVAL_DOCUMENT", "output_dimensionality": 4}
    assert seen["api_key"] == SECRET


def test_placeholder_api_key_counts_as_not_configured(make_client, monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "REPLACE_WITH_YOUR_GEMINI_API_KEY")
    make_client()
    assert embeddings.is_configured() is False
    with pytest.raises(AppError):
        embeddings.ensure_configured()
