"""REAL Gemini integration tests. Skipped unless GEMINI_API_KEY/GOOGLE_API_KEY is set.

These tests make real API calls and may incur quota/cost. They never print the key.
"""
import os

import pytest

from app.config import Settings, get_settings
from app.rag import embeddings, generation

has_key = bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))
pytestmark = pytest.mark.skipif(not has_key, reason="GEMINI_API_KEY/GOOGLE_API_KEY not set (real Gemini test skipped)")


def test_real_gemini_query_embedding_dimension():
    get_settings.cache_clear()
    settings = get_settings()
    vec = embeddings.embed_query("What is this document about?")
    assert len(vec) == settings.embedding_dimensions


def test_real_gemini_generation_returns_grounded_or_fallback():
    get_settings.cache_clear()
    answer = generation.generate_answer(
        "What is DocuMind?",
        [{"filename": "doc.pdf", "page": 1, "text": "DocuMind is a document question answering application."}],
    )
    assert isinstance(answer, str) and answer.strip()
