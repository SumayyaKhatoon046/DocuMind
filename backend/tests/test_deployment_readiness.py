"""Deployment-readiness checks: Render/Vercel configuration, cookies and migrations.

These are fast, offline checks. They read the repository's deployment files and validate the
fail-safes that prevent a broken production deploy. No credentials or network are used.
"""
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.migrations import MigrationError, read_plan, validate_database_url
from app.startup_checks import find_production_problems, find_production_warnings

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- cookie path
def test_refresh_cookie_path_accepts_absolute_paths():
    for value in ("/", "/auth", "/api/auth"):
        assert Settings(_env_file=None, refresh_cookie_path=value).refresh_cookie_path == value


@pytest.mark.parametrize(
    "value",
    ["api/auth", "/api/auth/", "//api/auth", "/api auth", "/api/auth?x=1", "/api/auth#x"],
)
def test_refresh_cookie_path_rejects_bad_values(value):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, refresh_cookie_path=value)


# --------------------------------------------------------------------------- warnings
def _warnings(**overrides) -> list[str]:
    values = {
        "app_env": "production",
        # R2 avoids the intentional temporary-storage warning in the baseline.
        "storage_backend": "r2",
        "refresh_cookie_path": "/api/auth",
        "database_url_direct": "postgresql://user:pass@direct.example.com:5432/documind?sslmode=require",
        "max_file_size_mb": 4,
        "max_files_per_upload": 1,
    }
    values.update(overrides)
    return find_production_warnings(Settings(_env_file=None, **values))


def test_proxy_safe_production_has_no_warnings():
    assert _warnings() == []


def test_production_warns_about_the_default_cookie_path_behind_the_proxy():
    warnings = _warnings(refresh_cookie_path="/auth")
    assert any("REFRESH_COOKIE_PATH" in warning and "/api/auth" in warning for warning in warnings)


def test_production_warns_when_local_storage_dir_is_empty():
    warnings = _warnings(storage_backend="local", storage_dir="")
    assert any("STORAGE_DIR is empty" in warning for warning in warnings)


def test_production_requires_the_direct_neon_url():
    settings = Settings(
        _env_file=None,
        app_env="production",
        database_url="postgresql://user:pass@ep-example-pooler.aws.neon.tech/documind?sslmode=require",
        database_url_direct="",
    )
    problems = find_production_problems(settings)
    assert any("DATABASE_URL_DIRECT is required" in problem for problem in problems)


# --------------------------------------------------------------------------- Render
def test_render_blueprint_uses_the_database_ready_health_check():
    render = _text(ROOT / "render.yaml")
    assert "healthCheckPath: /ready" in render
    assert "healthCheckPath: /health" not in render


def test_render_blueprint_builds_migrations_and_starts_gunicorn():
    render = _text(ROOT / "render.yaml")
    assert "pip install -r requirements.txt" in render
    assert "python scripts/migrate.py --apply" in render
    assert "gunicorn app.main:app" in render
    assert "uvicorn.workers.UvicornWorker" in render
    assert "--workers 1" in render
    assert "0.0.0.0:$PORT" in render


def test_render_blueprint_sets_proxy_safe_runtime_values():
    render = _text(ROOT / "render.yaml")
    expected = {
        "APP_ENV": "production",
        "STORAGE_BACKEND": "local",
        "STORAGE_DIR": "/tmp/documind",
        "REFRESH_COOKIE_PATH": "/api/auth",
        "MAX_FILE_SIZE_MB": "4",
        "MAX_FILES_PER_UPLOAD": "1",
        "AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE": "300",
        "FORWARDED_ALLOW_IPS": "127.0.0.1",
    }
    for name, value in expected.items():
        assert re.search(
            rf"key:\s*{name}\s*\n\s*value:\s*\"?{re.escape(value)}\"?", render
        ), name


def test_render_blueprint_declares_each_secret_without_a_value():
    render = _text(ROOT / "render.yaml")
    for name in (
        "DATABASE_URL",
        "DATABASE_URL_DIRECT",
        "JWT_SECRET",
        "INDEX_SIGNING_KEY",
        "GOOGLE_API_KEY",
        "ALLOWED_ORIGINS",
        "EMAIL_PROVIDER",
        "RESEND_API_KEY",
        "EMAIL_FROM",
        "EMAIL_VERIFICATION_BASE_URL",
        "PASSWORD_RESET_BASE_URL",
    ):
        assert re.search(rf"key:\s*{name}\s*\n\s*sync:\s*false\b", render), name


# --------------------------------------------------------------------------- Vercel
def test_only_one_vercel_config_file_exists():
    assert (FRONTEND / "vercel.mjs").is_file()
    assert not (FRONTEND / "vercel.json").exists()


def test_vercel_config_reads_the_environment_not_a_placeholder():
    text = _text(FRONTEND / "vercel.mjs")
    assert "RENDER_BACKEND_URL" in text
    assert "REPLACE_WITH" not in text
    assert "onrender.com" not in text
    assert '"/api/(.*)"' in text
    assert '"/index.html"' in text


def test_frontend_env_example_explains_the_build_time_values():
    text = _text(FRONTEND / ".env.example")
    assert "RENDER_BACKEND_URL" in text and "vercel.mjs" in text
    assert "VITE_API_BASE_URL=/api" in text


def test_deployment_guide_documents_the_dynamic_vercel_flow():
    text = _text(ROOT / "DEPLOYMENT.md")
    assert "RENDER_BACKEND_URL" in text and "vercel.mjs" in text
    assert "frontend/vercel.json" not in text


# --------------------------------------------------------------------------- dependencies
def test_requirements_include_the_render_server_and_database_driver():
    text = _text(ROOT / "backend" / "requirements.txt")
    assert re.search(r"^gunicorn==", text, re.M)
    assert re.search(r"^psycopg\[binary\]==", text, re.M)
    assert re.search(r"^psycopg-pool==", text, re.M)


# --------------------------------------------------------------------------- migrations
def test_migrations_are_additive_and_recorded_in_a_ledger():
    plan = read_plan()
    assert plan and [version for version, _ in plan] == sorted(version for version, _ in plan)
    for _, sql in plan:
        assert "CREATE TABLE IF NOT EXISTS" in sql or "CREATE INDEX IF NOT EXISTS" in sql
    assert "schema_migrations" in _text(ROOT / "backend" / "app" / "migrations.py")


@pytest.mark.parametrize(
    "dsn",
    [
        "",
        "REPLACE_WITH_CONNECTION_STRING",
        "postgresql://USER:PASSWORD@HOST:5432/DATABASE?sslmode=require",
    ],
)
def test_placeholder_database_urls_are_refused(dsn):
    with pytest.raises(MigrationError):
        validate_database_url(dsn, allow_local=True)


def test_remote_database_url_requires_tls():
    with pytest.raises(MigrationError, match="sslmode=require"):
        validate_database_url("postgresql://user:pass@db.example.com:5432/documind", allow_local=True)


def test_local_database_url_is_allowed_without_tls():
    validate_database_url("postgresql://user:pass@localhost:5432/documind?sslmode=disable", allow_local=True)


def test_migrate_script_requires_the_direct_neon_url_without_fallback():
    text = _text(ROOT / "backend" / "scripts" / "migrate.py")
    assert "resolve_migration_dsn" in text
    assert "settings.database_url_direct or settings.database_url" not in text
    assert "settings.database_url" not in text
