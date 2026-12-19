"""Deployment-readiness checks: Render/Vercel configuration, cookies and migrations.

These are fast, offline checks. They read the repository's deployment files and validate the
fail-safes that prevent a broken production deploy. No credentials or network are used.
"""
import json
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


def test_render_blueprint_keeps_migrations_out_of_build_and_starts_gunicorn():
    render = _text(ROOT / "render.yaml")
    assert "pip install -r requirements.txt" in render
    # Migrations are a separate, operator-approved step, never part of a build.
    assert "migrate.py" not in render
    assert "gunicorn app.main:app" in render
    assert "uvicorn.workers.UvicornWorker" in render
    assert "--workers 1" in render
    assert "0.0.0.0:$PORT" in render


def test_render_blueprint_sets_proxy_safe_runtime_values():
    render = _text(ROOT / "render.yaml")
    expected = {
        "APP_ENV": "production",
        "STORAGE_BACKEND": "r2",
        "STORAGE_DIR": "/tmp/documind",
        "REFRESH_COOKIE_PATH": "/api/auth",
        "MAX_FILE_SIZE_MB": "10",
        "MAX_FILES_PER_UPLOAD": "1",
        "AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE": "300",
        "FORWARDED_ALLOW_IPS": "127.0.0.1",
        "WORKER_SHUTDOWN_TIMEOUT_SECONDS": "30",
        "R2_ENDPOINT": "https://s3.filebase.io",
        "R2_REGION": "auto",
    }
    for name, value in expected.items():
        assert re.search(
            rf"key:\s*{name}\s*\n\s*value:\s*\"?{re.escape(value)}\"?", render
        ), name


def test_render_shutdown_window_exceeds_graceful_timeout_exceeds_drain():
    render = _text(ROOT / "render.yaml")
    graceful = int(re.search(r"--graceful-timeout\s+(\d+)", render).group(1))
    drain = int(
        re.search(
            r"key:\s*WORKER_SHUTDOWN_TIMEOUT_SECONDS\s*\n\s*value:\s*(\d+)", render
        ).group(1)
    )
    # maxShutdownDelaySeconds is unsupported on the free plan (Render rejects
    # the blueprint), so it must stay absent and the platform default applies.
    assert "maxShutdownDelaySeconds" not in render

    assert graceful >= drain + 10, "Gunicorn must outlast the app drain with a margin"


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
        "R2_ACCOUNT_ID",
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
        "R2_BUCKET",
    ):
        assert re.search(rf"key:\s*{name}\s*\n\s*sync:\s*false\b", render), name


def test_render_blueprint_pins_filebase_region_and_describes_it_as_production():
    render = _text(ROOT / "render.yaml")
    assert re.search(r"key:\s*R2_REGION\s*\n\s*value:\s*\"?auto\"?", render)
    assert re.search(
        r"key:\s*R2_ENDPOINT\s*\n\s*value:\s*\"?https://s3\.filebase\.io\"?", render
    )
    assert "Production artifact storage is Filebase" in render
    assert "Production artifact storage is Cloudflare R2" not in render
    assert "Cloudflare R2 is the supported alternative" in render


def test_storage_docs_describe_filebase_production_and_cloudflare_only_account_id():
    deployment = _text(ROOT / "DEPLOYMENT.md")
    readme = _text(ROOT / "README.md")
    env_example = _text(ROOT / "backend" / ".env.example")
    render = _text(ROOT / "render.yaml")

    # Filebase is the configured production provider; Cloudflare stays as alternative.
    for text in (deployment, env_example, render):
        assert "Production artifact storage is Cloudflare R2" not in text
        assert "Production deployment uses Cloudflare R2" not in text
    assert "Filebase (S3-compatible, private bucket; Cloudflare R2 is the alternative)" in deployment
    assert "### Cloudflare R2 (alternative)" in deployment
    assert "Production deployment uses Filebase" in env_example
    assert "**Filebase** (private bucket" in readme

    # R2_ACCOUNT_ID is required only for Cloudflare R2 with no explicit endpoint.
    assert "`R2_ACCOUNT_ID` | only for Cloudflare R2 with no explicit endpoint" in deployment
    assert "| `R2_ACCOUNT_ID` | when R2 |" not in deployment
    assert "required only for Cloudflare R2 with no explicit endpoint" in readme
    assert "`R2_ACCOUNT_ID` / `R2_ACCESS_KEY_ID`" not in readme


# --------------------------------------------------------------------------- Vercel
def test_only_one_vercel_config_file_exists():
    # vercel.json is the single active static configuration filename; vercel.ts
    # (the former dynamic entry point) and vercel.mjs must not exist as competing
    # config files. vercel.config.mjs remains only as a pure logic module.
    assert (FRONTEND / "vercel.json").is_file()
    assert not (FRONTEND / "vercel.ts").exists()
    assert not (FRONTEND / "vercel.mjs").exists()
    assert (FRONTEND / "vercel.config.mjs").is_file()


def test_vercel_config_pins_the_render_origin_not_a_placeholder():
    text = _text(FRONTEND / "vercel.json")
    stat = json.loads(text)
    assert "REPLACE_WITH" not in text
    assert stat["rewrites"][0] == {
        "source": "/api/(.*)",
        "destination": "https://documind-api-2bfz.onrender.com/$1",
    }
    # The API rewrite must stay ahead of the SPA fallback.
    assert stat["rewrites"][-1] == {"source": "/(.*)", "destination": "/index.html"}


def test_frontend_env_example_explains_the_build_time_values():
    text = _text(FRONTEND / ".env.example")
    assert "vercel.json" in text
    assert "VITE_API_BASE_URL=/api" in text


def test_deployment_guide_documents_the_static_vercel_flow():
    text = _text(ROOT / "DEPLOYMENT.md")
    assert "frontend/vercel.json" in text
    assert "VITE_API_BASE_URL=/api" in text


# --------------------------------------------------------------------------- Batch 4: deployment safeguards
def test_render_commands_never_apply_migrations_and_pin_keepalive():
    """Batch 4 G1: neither the build nor the start command may run migrations
    (explicit operator CLI only), and the keep-alive setting is pinned."""
    render = _text(ROOT / "render.yaml")
    build = re.search(r"^\s*buildCommand:\s*(.+)$", render, flags=re.M).group(1)
    start = re.search(r"^\s*startCommand:\s*(.+)$", render, flags=re.M).group(1)
    assert "migrate.py" not in build
    assert "migrate.py" not in start
    assert "--keep-alive 2" in start


def test_preflight_script_matches_current_deployment_policy():
    """Batch 4 G1: the preflight script must not expect the old policy
    (migrations in the build command, ephemeral local storage in production)."""
    text = _text(ROOT / "scripts" / "preflight.py")
    assert '"python scripts/migrate.py --apply" in build_cmd' not in text
    assert '"migrate.py" not in build_cmd' in text
    assert '"STORAGE_BACKEND": "r2"' in text
    assert '"STORAGE_BACKEND": "local"' not in text


def test_deployment_documents_batch1_auth_variables():
    """Batch 4 G1: DEPLOYMENT.md's env tables must mention the Batch 1 auth
    hardening variables (also present in Settings/.env.example/render.yaml)."""
    text = _text(ROOT / "DEPLOYMENT.md")
    for name in (
        "AUTH_PEER_IP_RATE_LIMIT_PER_MINUTE",
        "LOGIN_BACKOFF_THRESHOLD",
        "LOGIN_BACKOFF_BASE_SECONDS",
        "LOGIN_BACKOFF_MAX_SECONDS",
        "BREACHED_PASSWORD_CHECK_ENABLED",
        "BREACHED_PASSWORD_TIMEOUT_SECONDS",
        "MFA_CHALLENGE_TTL_MINUTES",
        "MAX_CONCURRENT_PROCESSING_JOBS",
    ):
        assert name in text, name


def test_vercel_config_pins_install_build_and_output():
    """Batch 4 G1: Vercel commands are pinned in the static vercel.json
    instead of relying on dashboard defaults diverging from the repo;
    vercel.mjs itself is not a supported filename."""
    stat = json.loads(_text(FRONTEND / "vercel.json"))
    assert stat["installCommand"] == "npm ci"
    assert stat["buildCommand"] == "npm run build"
    assert stat["outputDirectory"] == "dist"


def test_static_vercel_config_preserves_security_headers():
    stat = json.loads(_text(FRONTEND / "vercel.json"))
    rule = next(item for item in stat["headers"] if item["source"] == "/(.*)")
    headers = {item["key"]: item["value"] for item in rule["headers"]}
    assert headers["Content-Security-Policy"].startswith("default-src 'self'")
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert "unsafe-eval" not in headers["Content-Security-Policy"]
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["X-Frame-Options"] == "DENY"
    assert headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert "camera=()" in headers["Permissions-Policy"]
    # Static config cannot condition HSTS on the deployment environment, so it
    # is always emitted (still without includeSubDomains, as before).
    assert headers["Strict-Transport-Security"] == "max-age=31536000"
    assert "includeSubDomains" not in headers["Strict-Transport-Security"]


# --------------------------------------------------------------------------- Batch 4 G2: env contract
def test_render_env_keys_are_settings_or_platform_vars():
    """Task 10: every render.yaml env key must be a real Settings field or one
    of the two documented platform variables (never a typo'd/unknown name that
    would silently do nothing at runtime)."""
    from app.config import Settings

    render = _text(ROOT / "render.yaml")
    keys = set(re.findall(r"key:\s*([A-Z][A-Z0-9_]*)", render))
    platform = {"PYTHON_VERSION", "FORWARDED_ALLOW_IPS"}
    assert keys - {name.upper() for name in Settings.model_fields} - platform == set()


def test_render_sync_false_keys_are_the_documented_dashboard_set():
    """Task 10: the dashboard-only (sync: false) set is exactly the documented
    secret/deployment-specific keys -- nothing secret may be pinned by value,
    and no documented dashboard value may quietly become a committed pin."""
    render = _text(ROOT / "render.yaml")
    sync_false = set(re.findall(r"key:\s*([A-Z][A-Z0-9_]*)\s*\n\s*sync:\s*false", render))
    assert sync_false == {
        "ALLOWED_ORIGINS",
        "DATABASE_URL",
        "DATABASE_URL_DIRECT",
        "EMAIL_FROM",
        "EMAIL_PROVIDER",
        "EMAIL_VERIFICATION_BASE_URL",
        "GOOGLE_API_KEY",
        "INDEX_SIGNING_KEY",
        "JWT_SECRET",
        "PASSWORD_RESET_BASE_URL",
        "R2_ACCESS_KEY_ID",
        "R2_ACCOUNT_ID",
        "R2_BUCKET",
        "R2_SECRET_ACCESS_KEY",
        "RESEND_API_KEY",
    }


def test_frontend_build_config_contains_no_backend_secret_names():
    """Tasks 7/10: frontend build configuration files must never reference
    backend secret variable names (which would invite VITE_-style exposure)."""
    for name in ("vercel.json", "vercel.config.mjs", "build-env.mjs", "vite.config.js"):
        text = _text(FRONTEND / name)
        for secret in (
            "JWT_SECRET",
            "DATABASE_URL",
            "GOOGLE_API_KEY",
            "R2_SECRET",
            "SMTP_PASSWORD",
            "RESEND_API_KEY",
            "INDEX_SIGNING_KEY",
        ):
            assert secret not in text, f"{name} mentions {secret}"


# --------------------------------------------------------------------------- Batch 4 G3: shutdown chain + preflight
def test_render_shutdown_chain_values_are_consistent():
    """Task 11: Gunicorn graceful timeout (45) > app drain (30) with at least
    the documented 10s margin -- parsed from the actual files, not hardcoded
    copies. `maxShutdownDelaySeconds` must stay absent: Render rejects it on
    the free plan, so the platform default window applies."""
    render = _text(ROOT / "render.yaml")
    assert "maxShutdownDelaySeconds" not in render
    graceful = int(re.search(r"--graceful-timeout\s+(\d+)", render).group(1))
    drain = int(
        re.search(
            r"key:\s*WORKER_SHUTDOWN_TIMEOUT_SECONDS\s*\n\s*value:\s*(\d+)", render
        ).group(1)
    )
    assert graceful > drain
    assert graceful - drain >= 10
    assert "--keep-alive 2" in render


def test_preflight_script_passes_on_the_current_tree():
    """Tasks 14/20: the release preflight must pass against the current tree
    (render/vercel/docs/migrations all consistent) and print no secrets."""
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "preflight.py")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
    assert "0 failed" in result.stdout
    assert "SENTINEL" not in result.stdout


def test_preflight_checks_required_migration_files():
    """Task 14: preflight must verify all three required migration files exist
    (offline file check only -- it never applies migrations)."""
    text = _text(ROOT / "scripts" / "preflight.py")
    for version in ("001_auth.sql", "002_documents.sql", "003_mfa.sql"):
        assert version in text


def test_ci_python_version_matches_render_pin():
    """Batch 4 G4 (Task 17): CI must test on the same CPython patch version
    Render deploys (3.11.11), not a floating 3.11.x resolution."""
    ci = _text(ROOT / ".github" / "workflows" / "ci.yml")
    render = _text(ROOT / "render.yaml")
    render_pin = re.search(r"key:\s*PYTHON_VERSION\s*\n\s*value:\s*\"?(\d+\.\d+\.\d+)\"?", render).group(1)
    ci_versions = re.findall(r'python-version:\s*"?(\d+\.\d+(?:\.\d+)?)"?', ci)
    assert ci_versions and all(v == render_pin for v in ci_versions)


def test_ci_runs_dependency_audits_without_silently_ignoring_failures():
    """Batch 4 G4 (Task 16): both ecosystems get a vulnerability audit step,
    and no step may swallow failures (no continue-on-error anywhere)."""
    ci = _text(ROOT / ".github" / "workflows" / "ci.yml")
    assert "pip-audit" in ci
    assert "npm audit" in ci
    assert "continue-on-error" not in ci


def test_gitignore_excludes_env_local_databases_and_storage_artifacts():
    """Batch 4 G4 (Task 18): packaging rules must keep env files, local
    databases and runtime storage artifacts out of any future commit."""
    lines = {line.strip() for line in _text(ROOT / ".gitignore").splitlines()}
    for required in (".env", "*.db", "*.sqlite3", "backend/app/storage/*"):
        assert required in lines, required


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


# --------------------------------------------------------------------------- frontend secret boundary
FRONTEND_SECRET_NAMES = (
    "JWT_SECRET",
    "INDEX_SIGNING_KEY",
    "RESEND_API_KEY",
    "DATABASE_URL",
    "R2_SECRET_ACCESS_KEY",
    "GOOGLE_API_KEY",
    "SMTP_PASSWORD",
)
FRONTEND_ALLOWED_ENV = frozenset({"DEV", "PROD", "MODE"})
FRONTEND_APPROVED_VITE = frozenset(
    {"VITE_API_BASE_URL", "VITE_MAX_FILE_MB", "VITE_MAX_FILES"}
)
_ENV_META = re.compile(r"import\.meta\.env")
_ENV_DOT_NAME = re.compile(r"\??\.\s*([A-Za-z_][A-Za-z0-9_]*)")


def _frontend_env_violations(sources: dict[str, str]) -> list[str]:
    """Return unsafe env accesses in frontend source.

    Every ``import.meta.env`` occurrence must be a direct dotted read of DEV/PROD/MODE
    or an approved VITE_ variable. Bracket/aliased access and any ``process.env`` are
    rejected, as are VITE_-prefixed backend secret names.
    """
    offenders: set[str] = set()
    for label, text in sources.items():
        if re.search(r"\bprocess\.env\b", text):
            offenders.add(f"{label}:process.env")
        for match in _ENV_META.finditer(text):
            rest = text[match.end() :]
            if rest.startswith("[") or rest.startswith("?.["):
                offenders.add(f"{label}:import.meta.env[...]")
                continue
            name_match = _ENV_DOT_NAME.match(rest)
            if not name_match:
                offenders.add(f"{label}:dynamic import.meta.env")
                continue
            name = name_match.group(1)
            if name in FRONTEND_ALLOWED_ENV:
                continue
            if not name.startswith("VITE_"):
                offenders.add(f"{label}:{name}")
                continue
            if (
                name not in FRONTEND_APPROVED_VITE
                or name[len("VITE_") :] in FRONTEND_SECRET_NAMES
            ):
                offenders.add(f"{label}:{name}")
        for secret in FRONTEND_SECRET_NAMES:
            if f"VITE_{secret}" in text:
                offenders.add(f"{label}:VITE_{secret}")
    return sorted(offenders)


@pytest.mark.parametrize(
    "source",
    [
        "const a = import.meta.env.DEV;",
        "const b = import.meta.env.PROD;",
        "const c = import.meta.env.MODE;",
        "const d = import.meta.env.VITE_API_BASE_URL;",
        "const e = import.meta.env.VITE_MAX_FILES;",
        "const f = import.meta.env?.VITE_MAX_FILE_MB;",
    ],
)
def test_frontend_env_scanner_accepts_approved_access(source):
    assert _frontend_env_violations({"sample.js": source}) == []


@pytest.mark.parametrize(
    "source",
    [
        'const a = import.meta.env["JWT_SECRET"];',
        "const b = import.meta.env.JWT_SECRET;",
        "const c = import.meta.env.VITE_JWT_SECRET;",
        "const d = import.meta.env.VITE_UNKNOWN;",
        "const e = process.env.JWT_SECRET;",
        "const f = import.meta.env; f['JWT_SECRET'];",
    ],
)
def test_frontend_env_scanner_rejects_unsafe_access(source):
    assert _frontend_env_violations({"sample.js": source}) != []


def test_frontend_source_never_references_backend_secrets():
    sources = {
        str(path.relative_to(FRONTEND)): _text(path)
        for path in sorted((FRONTEND / "src").rglob("*"))
        if path.is_file() and path.suffix in {".js", ".jsx", ".css"}
    }
    assert _frontend_env_violations(sources) == []


def test_frontend_env_example_exposes_only_vite_variables():
    names = re.findall(r"^([A-Z][A-Z0-9_]+)=", _text(FRONTEND / ".env.example"), re.M)
    assert names
    assert all(name.startswith("VITE_") for name in names), names
