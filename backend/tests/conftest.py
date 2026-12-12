import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings

# Test-process hard guarantee: backend/.env is never consulted.
# 1. Disable the dotenv source before any Settings instance exists (conftest is imported
#    before test modules and fixtures).
Settings.model_config["env_file"] = None

_BACKEND_ENV = Path(__file__).resolve().parents[1] / ".env"


def _block_backend_env(event: str, args: tuple) -> None:
    """Audit hook: refuse to open the exact backend/.env path (nothing is read)."""
    if event != "open" or not args or isinstance(args[0], int):
        return
    try:
        target = os.fsdecode(args[0])
    except (TypeError, ValueError):
        return
    if os.path.basename(target) != ".env":
        return
    if os.path.normcase(os.path.abspath(target)) == os.path.normcase(
        os.path.abspath(_BACKEND_ENV)
    ):
        raise RuntimeError("backend/.env must not be opened during tests")


sys.addaudithook(_block_backend_env)

GOOD_KEY = "k" * 48


@pytest.fixture
def make_client(monkeypatch, tmp_path):
    def _make(key=GOOD_KEY, origins="http://localhost:5173"):
        monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
        monkeypatch.setenv("ALLOWED_ORIGINS", origins)
        # Hermetic tests: never let a developer's real backend/.env database or email
        # credentials leak in. `make_api` calls monkeypatch.setenv for tests that need a
        # specific value BEFORE this fixture runs, so only fill in values that are absent.
        hermetic_defaults = {
            "APP_ENV": "development",
            "DATABASE_URL": "",
            "DATABASE_URL_DIRECT": "",
            # Never contact the live HIBP range service from tests, even in
            # production-mode fixtures. Tests that exercise the check set it to
            # "true" explicitly (make_api env wins, as it is set before this runs)
            # and monkeypatch the fetch seam.
            "BREACHED_PASSWORD_CHECK_ENABLED": "false",
            "EMAIL_PROVIDER": "",
            "DEV_PRINT_EMAIL_TOKENS": "false",
            "RESEND_API_KEY": "",
            "EMAIL_FROM": "",
            "SMTP_HOST": "",
            "SMTP_USERNAME": "",
            "SMTP_PASSWORD": "",
            "SMTP_FROM": "",
        }
        for name, value in hermetic_defaults.items():
            if name not in os.environ:
                monkeypatch.setenv(name, value)
        if key is None:
            # Force "missing" even when a developer's backend/.env defines a key. Deleting the
            # env var is not enough: pydantic-settings falls back to the dotenv file. An empty
            # env var still wins over dotenv and key_status() treats it as missing.
            monkeypatch.setenv("INDEX_SIGNING_KEY", "")
        else:
            monkeypatch.setenv("INDEX_SIGNING_KEY", key)
        get_settings.cache_clear()
        from app.main import create_app

        return TestClient(create_app())

    yield _make
    get_settings.cache_clear()


# ---------------------------------------------------------------------------------------
# Phase 2 fixtures. No test below needs a real Gemini key or network access.
# ---------------------------------------------------------------------------------------
import hashlib
import uuid

import numpy as np


def fake_vectors(texts, dim):
    """Deterministic fake 'embeddings': the same text always gives the same unit vector."""
    rows = []
    for t in texts:
        seed = int.from_bytes(hashlib.sha256(t.encode()).digest()[:8], "big")
        v = np.random.default_rng(seed).normal(size=dim).astype(np.float32)
        rows.append(v / np.linalg.norm(v))
    return np.vstack(rows) if rows else np.zeros((0, dim), dtype=np.float32)


@pytest.fixture
def new_session():
    """Call it to get a fresh session ID and its headers."""

    def _new():
        sid = str(uuid.uuid4())
        return sid, {"X-Session-ID": sid}

    return _new


@pytest.fixture
def fake_embed(monkeypatch):
    """Replace the Gemini call with the fake above."""
    calls = []

    def _embed(texts):
        calls.append(list(texts))
        return fake_vectors(texts, get_settings().embedding_dimensions)

    monkeypatch.setattr("app.rag.embeddings.embed_documents", _embed)
    _embed.calls = calls
    return _embed


@pytest.fixture
def make_api(make_client, monkeypatch, fake_embed):
    """Build a test client with small limits and a fake embedder. Pass env overrides as kwargs."""

    def _make(key=GOOD_KEY, **env):
        defaults = {
            "GOOGLE_API_KEY": "test-key-not-real",
            "EMBEDDING_DIMENSIONS": "8",
            "MAX_FILE_SIZE_MB": "0.05",  # about 52 KB, so the 'too large' test stays fast
        }
        defaults.update({k.upper(): str(v) for k, v in env.items()})
        for name, value in defaults.items():
            monkeypatch.setenv(name, value)
        return make_client(key=key)

    return _make


# ---------------------------------------------------------------------------------------
# Phase 3 fixtures (chat). Still no network and no real key: both Gemini calls are faked.
# ---------------------------------------------------------------------------------------
import types as _types


def gemini_reply(text, finish="STOP", thought_text=None):
    """A stand-in for the SDK's generate_content() response."""
    parts = []
    if thought_text is not None:
        parts.append(_types.SimpleNamespace(text=thought_text, thought=True))
    parts.append(_types.SimpleNamespace(text=text, thought=None))
    return _types.SimpleNamespace(
        prompt_feedback=None,
        candidates=[
            _types.SimpleNamespace(
                finish_reason=_types.SimpleNamespace(value=finish),
                content=_types.SimpleNamespace(parts=parts),
            )
        ],
    )


@pytest.fixture
def fake_llm(monkeypatch):
    """Replace the Gemini text call. Set `.reply` (a response or text) and read `.messages`."""
    state = _types.SimpleNamespace(messages=[], reply="Fake answer.")

    def _call(user_message):
        state.messages.append(user_message)
        reply = state.reply
        if isinstance(reply, BaseException):
            raise reply
        return gemini_reply(reply) if isinstance(reply, str) else reply

    monkeypatch.setattr("app.rag.generation._call_gemini_text", _call)
    return state


@pytest.fixture
def fake_query(monkeypatch):
    """Replace the question embedding. Call `fake_query.aim_at(text)` to make every question
    'point at' that chunk text (similarity 1.0 with that chunk, random with the others)."""
    state = _types.SimpleNamespace(target="", questions=[], error=None)

    def _embed(question):
        state.questions.append(question)
        if state.error:
            raise state.error
        return fake_vectors([state.target], get_settings().embedding_dimensions)

    def aim_at(text):
        state.target = text

    state.aim_at = aim_at
    monkeypatch.setattr("app.rag.embeddings.embed_query", _embed)
    return state
