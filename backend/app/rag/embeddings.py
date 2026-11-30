"""Turn text into vectors with Gemini (RETRIEVAL_DOCUMENT for chunks, RETRIEVAL_QUERY for questions).

* Texts are sent in batches (Gemini accepts up to 100 per request).
* 429 (rate limit) and 5xx (server trouble) are retried with exponential backoff.
* After the last retry a clear PipelineError is raised.
* The response is validated (right count, right length, real numbers) before use.
* The API key is read from settings only. It is never logged or put in an error message.

Phase 3 adds `embed_query` for the user's question. It uses the SAME model and the SAME output
dimension as indexing (required for the vectors to be comparable) but the query task type
RETRIEVAL_QUERY, which is the counterpart Gemini documents for RETRIEVAL_DOCUMENT vectors.

NOTE (honest limitation): the exact google-genai SDK call in `_call_gemini` could not be
executed while building this phase (no network in the build environment). All tests mock
this one function. If your first real upload fails with EMBEDDING_* errors, look here first.
"""
import logging
import math
import random
import time

import numpy as np

from app.config import get_settings
from app.errors import AppError
from app.processing.errors import PipelineError

logger = logging.getLogger("documind")

_BACKOFF_BASE_SECONDS = 1.0
_BACKOFF_MAX_SECONDS = 30.0


class EmbeddingError(PipelineError):
    """Embedding failed. `code` says why (rate limit, server error, bad response...)."""


class EmbeddingHTTPError(Exception):
    """What `_call_gemini` raises on a failed request. status is None for network errors."""

    def __init__(self, status: int | None):
        super().__init__(f"embedding request failed (status {status})")
        self.status = status


def is_configured() -> bool:
    """True if GOOGLE_API_KEY looks like a real key (set, and not the .env.example placeholder)."""
    key = get_settings().google_api_key.strip()
    return bool(key) and not key.startswith("REPLACE_")


def ensure_configured() -> None:
    """Fail fast (503) if the Gemini key is not set, before we accept any upload."""
    if not is_configured():
        raise AppError(
            503,
            "EMBEDDING_NOT_CONFIGURED",
            "The server is missing GOOGLE_API_KEY. The administrator must set it (see README).",
        )


_DOCUMENT_TASK = "RETRIEVAL_DOCUMENT"
_QUERY_TASK = "RETRIEVAL_QUERY"


def _embed_request(batch: list[str], task_type: str, timeout_seconds: float | None = None) -> list[list[float]]:
    """One real request to Gemini. Returns one list of floats per input text."""
    settings = get_settings()
    from google import genai
    from google.genai import errors, types

    try:
        client_args = {"api_key": settings.google_api_key.strip()}
        if timeout_seconds is not None:  # Phase 3: a person is waiting, so do not hang
            client_args["http_options"] = types.HttpOptions(timeout=int(timeout_seconds * 1000))
        client = genai.Client(**client_args)
        response = client.models.embed_content(
            model=settings.gemini_embedding_model,
            contents=batch,
            config=types.EmbedContentConfig(
                task_type=task_type,
                output_dimensionality=settings.embedding_dimensions,
            ),
        )
        return [list(e.values) for e in (response.embeddings or [])]
    except errors.APIError as exc:
        # Keep only the HTTP status. The SDK message might echo request details.
        raise EmbeddingHTTPError(getattr(exc, "code", None)) from None
    except Exception as exc:
        logger.warning("Embedding request failed (%s)", type(exc).__name__)
        raise EmbeddingHTTPError(None) from None


def _call_gemini(batch: list[str]) -> list[list[float]]:
    """Embed chunks for storage (Phase 2 behaviour, unchanged)."""
    return _embed_request(batch, _DOCUMENT_TASK)


def _call_gemini_query(batch: list[str]) -> list[list[float]]:
    """Embed a question for searching (Phase 3)."""
    return _embed_request(batch, _QUERY_TASK, get_settings().query_embedding_timeout_seconds)


def _sleep_before_retry(attempt: int) -> None:
    delay = min(_BACKOFF_BASE_SECONDS * (2**attempt), _BACKOFF_MAX_SECONDS)
    time.sleep(delay + random.uniform(0, 0.5))  # jitter so retries don't all collide


def _embed_batch_with_retries(batch: list[str], max_retries: int, call=None) -> list[list[float]]:
    # `call` is looked up at run time (not as a default argument) so tests can replace it.
    for attempt in range(max_retries + 1):
        try:
            return (call or _call_gemini)(batch)
        except EmbeddingHTTPError as exc:
            retryable = exc.status is None or exc.status == 429 or exc.status >= 500
            if not retryable:
                if exc.status in (400, 401, 403):
                    raise EmbeddingError(
                        "EMBEDDING_AUTH_FAILED",
                        "Gemini rejected the request. Check that GOOGLE_API_KEY is valid and "
                        "allowed to use the embedding model.",
                    ) from None
                raise EmbeddingError(
                    "EMBEDDING_SERVICE_ERROR", f"Gemini returned an error (HTTP {exc.status})."
                ) from None
            if attempt == max_retries:
                if exc.status == 429:
                    raise EmbeddingError(
                        "EMBEDDING_RATE_LIMITED",
                        "Gemini is rate-limiting requests (HTTP 429) and retries did not help. "
                        "Wait a few minutes and upload again.",
                    ) from None
                raise EmbeddingError(
                    "EMBEDDING_SERVICE_ERROR",
                    "Gemini is temporarily unavailable and retries did not help. Try again later.",
                ) from None
            logger.warning(
                "Embedding attempt %d/%d failed (status %s); retrying",
                attempt + 1, max_retries + 1, exc.status,
            )
            _sleep_before_retry(attempt)
    raise AssertionError("unreachable")  # pragma: no cover


def _validate(vectors: list[list[float]], expected_count: int, dimension: int) -> np.ndarray:
    bad = EmbeddingError(
        "EMBEDDING_BAD_RESPONSE", "Gemini returned an unexpected response. Please try again."
    )
    if not isinstance(vectors, list) or len(vectors) != expected_count:
        raise bad
    try:
        array = np.asarray(vectors, dtype=np.float32)
    except (ValueError, TypeError):
        raise bad from None
    if array.ndim != 2 or array.shape != (expected_count, dimension):
        raise bad
    if not np.isfinite(array).all():
        raise bad
    return array


def embed_documents(texts: list[str]) -> np.ndarray:
    """Embed texts for storage. Returns a float32 array (len(texts), dimensions), L2-normalized.

    Normalizing matters: Gemini only returns unit-length vectors at its full size, and we
    use smaller ones. With unit vectors, inner-product search equals cosine similarity.
    """
    settings = get_settings()
    dimension = settings.embedding_dimensions
    parts: list[np.ndarray] = []
    for start in range(0, len(texts), settings.embedding_batch_size):
        batch = texts[start : start + settings.embedding_batch_size]
        raw = _embed_batch_with_retries(batch, settings.embedding_max_retries)
        parts.append(_validate(raw, len(batch), dimension))
    if not parts:
        return np.zeros((0, dimension), dtype=np.float32)
    matrix = np.vstack(parts)
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    if (norms == 0).any() or not math.isfinite(float(norms.sum())):
        raise EmbeddingError(
            "EMBEDDING_BAD_RESPONSE", "Gemini returned an unexpected response. Please try again."
        )
    return (matrix / norms).astype(np.float32)


def embed_query(question: str) -> np.ndarray:
    """Embed ONE question for searching. Returns a float32 vector of shape (1, dimensions),
    L2-normalized exactly like the stored chunk vectors (so inner product = cosine).

    Uses fewer retries than indexing (QUERY_EMBEDDING_MAX_RETRIES) because a person is waiting.
    Raises EmbeddingError (a PipelineError) with the same codes as indexing.
    """
    settings = get_settings()
    dimension = settings.embedding_dimensions
    raw = _embed_batch_with_retries(
        [question], settings.query_embedding_max_retries, call=_call_gemini_query
    )
    vector = _validate(raw, 1, dimension)
    norm = float(np.linalg.norm(vector))
    if norm == 0 or not math.isfinite(norm):
        raise EmbeddingError(
            "EMBEDDING_BAD_RESPONSE", "Gemini returned an unexpected response. Please try again."
        )
    return (vector / norm).astype(np.float32)
