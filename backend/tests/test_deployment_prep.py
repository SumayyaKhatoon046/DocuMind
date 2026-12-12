"""Deployment-prep checks: config, headers, and production safety."""



import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.startup_checks import find_production_warnings


GOOD_KEY = "k" * 48
GOOD_ORIGIN = "https://documind-demo.vercel.app"


def _prod_env(monkeypatch, tmp_path):
    values = {
        "APP_ENV": "production",
        "INDEX_SIGNING_KEY": GOOD_KEY,
        "GOOGLE_API_KEY": "test-key-not-real",
        "ALLOWED_ORIGINS": GOOD_ORIGIN,
        "STORAGE_DIR": str(tmp_path),
        "DATABASE_URL": "postgresql://user:pass@ep-example-pooler.example.com:5432/documind?sslmode=require",
        # Explicit: tests must never depend on a developer's backend/.env.
        "DATABASE_URL_DIRECT": "postgresql://user:pass@localhost:5432/documind?sslmode=require",
        "JWT_SECRET": "j" * 48,
        "EMAIL_PROVIDER": "resend",
        "RESEND_API_KEY": "re_test_key_not_real",
        "EMAIL_FROM": "DocuMind <noreply@example.com>",
        "EMAIL_VERIFICATION_BASE_URL": f"{GOOD_ORIGIN}/verify-email",
        "PASSWORD_RESET_BASE_URL": f"{GOOD_ORIGIN}/reset-password",
        "STORAGE_BACKEND": "r2",
        "R2_ACCOUNT_ID": "account",
        "R2_ACCESS_KEY_ID": "access-key-not-real",
        "R2_SECRET_ACCESS_KEY": "secret-not-real",
        "R2_BUCKET": "documind-bucket",
        "R2_ENDPOINT": "https://account.r2.cloudflarestorage.com",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()


def test_security_headers_present_in_production(monkeypatch, tmp_path):
    _prod_env(monkeypatch, tmp_path)
    from app.main import create_app

    with TestClient(create_app()) as client:
        r = client.get("/health")
    assert r.status_code == 200
    assert r.headers.get("x-content-type-options") == "nosniff"
    assert r.headers.get("x-frame-options") == "DENY"
    assert "max-age=" in r.headers.get("strict-transport-security", "")



def test_explicit_endpoint_makes_the_account_id_optional(monkeypatch, tmp_path):
    _prod_env(monkeypatch, tmp_path)
    monkeypatch.delenv("R2_ACCOUNT_ID", raising=False)
    get_settings.cache_clear()
    from app.main import create_app

    with TestClient(create_app()) as client:
        assert client.get("/health").status_code == 200


def test_account_id_is_still_required_without_an_endpoint(monkeypatch, tmp_path):
    _prod_env(monkeypatch, tmp_path)
    monkeypatch.delenv("R2_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("R2_ENDPOINT", raising=False)
    get_settings.cache_clear()
    from app.main import create_app

    with pytest.raises(RuntimeError, match="R2_ACCOUNT_ID"):
        with TestClient(create_app()):
            pass


def test_build_command_excludes_migrations_and_uses_gunicorn():
    from pathlib import Path

    content = (Path(__file__).resolve().parents[2] / "render.yaml").read_text()
    assert "migrate.py" not in content
    assert "gunicorn app.main:app" in content
    assert "--workers 1" in content
    assert "healthCheckPath: /ready" in content


def test_production_warns_when_upload_limits_exceed_the_proxy_envelope(monkeypatch, tmp_path):
    _prod_env(monkeypatch, tmp_path)
    warnings = find_production_warnings(Settings(_env_file=None))
    assert any("MAX_FILE_SIZE_MB=4" in warning for warning in warnings)


def test_production_does_not_warn_at_proxy_safe_upload_limits(monkeypatch, tmp_path):
    _prod_env(monkeypatch, tmp_path)
    monkeypatch.setenv("MAX_FILE_SIZE_MB", "4")
    monkeypatch.setenv("MAX_FILES_PER_UPLOAD", "1")
    warnings = find_production_warnings(Settings(_env_file=None))
    assert not any("MAX_FILE_SIZE_MB" in warning for warning in warnings)


def test_render_blueprint_sets_proxy_safe_limits_and_trusted_proxy():
    content = (Path(__file__).resolve().parents[2] / "render.yaml").read_text()
    assert re.search(r"key:\s*MAX_FILE_SIZE_MB\s*\n\s*value:\s*4\b", content)
    assert re.search(r"key:\s*MAX_FILES_PER_UPLOAD\s*\n\s*value:\s*1\b", content)
    assert re.search(r"key:\s*AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE\s*\n\s*value:\s*300\b", content)
    assert re.search(r"key:\s*FORWARDED_ALLOW_IPS\s*\n\s*value:\s*127\.0\.0\.1\b", content)
