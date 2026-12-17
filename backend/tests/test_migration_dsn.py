"""Direct migration DSN enforcement. No database connection is opened.

Neon's pooled endpoint runs PgBouncer in transaction mode, which does not guarantee
session-level advisory locks. Every migration path must therefore use
DATABASE_URL_DIRECT and must never fall back to the pooled DATABASE_URL.
"""
import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

from app.auth.repository import PostgresAuthRepository
from app.config import Settings
from app.errors import AppError
from app.migrations import (
    MigrationError,
    is_pooled_database_url,
    resolve_migration_dsn,
    validate_migration_database_url,
    validate_runtime_database_url,
)
from app.services.document_repo import PostgresDocumentRepository
from app.startup_checks import find_production_problems, run_startup_checks

ROOT = Path(__file__).resolve().parents[2]

POOLED = "postgresql://user:pass@ep-example-pooler.us-east-2.aws.neon.tech/documind?sslmode=require"
DIRECT = "postgresql://user:pass@ep-example.us-east-2.aws.neon.tech/documind?sslmode=require"
LOCAL = "postgresql://user:pass@localhost:5432/documind?sslmode=disable"

# Inputs that make urlsplit raise ValueError (unmatched bracketed IPv6 host).
MALFORMED_DSNS = [
    "postgresql://user:pass@[bad/db?sslmode=require",
    "postgresql://user:pass@[::1/db?sslmode=require",
]


def _settings(**overrides):
    values = {
        "app_env": "production",
        "database_url": POOLED,
        "database_url_direct": DIRECT,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_production_startup_fails_without_a_direct_url():
    problems = find_production_problems(_settings(database_url_direct=""))
    assert any("DATABASE_URL_DIRECT is required" in problem for problem in problems)
    with pytest.raises(RuntimeError, match="DATABASE_URL_DIRECT"):
        run_startup_checks(_settings(database_url_direct=""))


def test_production_startup_fails_for_a_blank_direct_url():
    problems = find_production_problems(_settings(database_url_direct="   "))
    assert any("DATABASE_URL_DIRECT is required" in problem for problem in problems)


def test_pooled_neon_host_is_rejected_for_migrations():
    assert is_pooled_database_url(POOLED)
    with pytest.raises(MigrationError, match="-pooler"):
        validate_migration_database_url(POOLED, allow_local=False)
    with pytest.raises(MigrationError, match="-pooler"):
        resolve_migration_dsn(_settings(database_url_direct=POOLED))
    problems = find_production_problems(_settings(database_url_direct=POOLED))
    assert any("-pooler" in problem for problem in problems)


def test_valid_direct_url_passes_without_opening_a_connection():
    validate_migration_database_url(DIRECT, allow_local=False)
    assert resolve_migration_dsn(_settings()) == DIRECT


def test_production_runtime_accepts_pooled_url():
    validate_runtime_database_url(POOLED, is_production=True)


@pytest.mark.parametrize(
    "dsn",
    [
        DIRECT,
        "postgresql://user:pass@db.example.com:5432/documind?sslmode=require",
    ],
)
def test_production_runtime_rejects_nonpooled_remote_urls(dsn):
    with pytest.raises(MigrationError, match="pooled Neon runtime"):
        validate_runtime_database_url(dsn, is_production=True)


@pytest.mark.parametrize(
    "dsn",
    [
        LOCAL,
        "postgresql://user:pass@localhost:5432/documind?sslmode=require",
        "postgresql://user:pass@127.0.0.1:5432/documind?sslmode=require",
        "postgresql://user:pass@127.0.0.2:5432/documind?sslmode=require",
        "postgresql://user:pass@[::1]:5432/documind?sslmode=require",
    ],
)
def test_production_runtime_rejects_localhost_and_loopback_urls(dsn):
    with pytest.raises(MigrationError, match="loopback") as excinfo:
        validate_runtime_database_url(dsn, is_production=True)
    assert "user:pass" not in str(excinfo.value)


@pytest.mark.parametrize("is_production", [True, False])
@pytest.mark.parametrize(
    "dsn",
    [
        "",
        "   ",
        "REPLACE_WITH_CONNECTION_STRING",
        "postgresql://USER:PASSWORD@HOST:5432/DATABASE?sslmode=require",
    ],
)
def test_runtime_url_rejects_placeholders(dsn, is_production):
    with pytest.raises(MigrationError, match="placeholder"):
        validate_runtime_database_url(dsn, is_production=is_production)


def test_production_runtime_rejects_pooled_url_without_tls():
    with pytest.raises(MigrationError, match="sslmode=require"):
        validate_runtime_database_url(
            POOLED.replace("?sslmode=require", ""), is_production=True
        )


def test_development_runtime_preserves_local_and_remote_configurations():
    validate_runtime_database_url(LOCAL, is_production=False)
    validate_runtime_database_url(
        "postgresql://user:pass@127.0.0.1:5432/documind?sslmode=disable",
        is_production=False,
    )
    validate_runtime_database_url(DIRECT, is_production=False)
    validate_runtime_database_url(POOLED, is_production=False)


def test_production_startup_reports_nonpooled_runtime_url_without_leaking_it():
    problems = find_production_problems(_settings(database_url=DIRECT))
    assert any(
        "DATABASE_URL" in problem and "pooled Neon runtime" in problem
        for problem in problems
    )
    assert not any("user:pass" in problem for problem in problems)


def test_production_startup_reports_loopback_runtime_url():
    problems = find_production_problems(_settings(database_url=LOCAL))
    assert any("loopback" in problem.lower() for problem in problems)


def test_repository_builders_reject_nonpooled_production_runtime_url():
    from app.auth.repository import build_repository
    from app.services.document_repo import build_document_repository

    with pytest.raises(AppError) as auth_exc:
        build_repository(_settings(database_url=DIRECT))
    assert auth_exc.value.code == "DATABASE_NOT_CONFIGURED"

    with pytest.raises(AppError) as document_exc:
        build_document_repository(_settings(database_url=DIRECT))
    assert document_exc.value.code == "DATABASE_NOT_CONFIGURED"


def test_production_never_falls_back_to_the_pooled_url():
    with pytest.raises(MigrationError, match="DATABASE_URL_DIRECT is required"):
        resolve_migration_dsn(_settings(database_url_direct=""))
    with pytest.raises(MigrationError, match="DATABASE_URL_DIRECT is required"):
        resolve_migration_dsn(_settings(app_env="development", database_url_direct=""))


def test_local_development_may_use_a_localhost_url():
    resolved = resolve_migration_dsn(
        _settings(app_env="development", database_url=LOCAL, database_url_direct="")
    )
    assert resolved == LOCAL


def test_repositories_require_a_dedicated_migration_dsn():
    with pytest.raises(MigrationError):
        PostgresAuthRepository(POOLED, "")
    with pytest.raises(MigrationError):
        PostgresDocumentRepository(POOLED, "")
    with pytest.raises(MigrationError, match="-pooler"):
        PostgresAuthRepository(POOLED, POOLED)
    with pytest.raises(MigrationError, match="-pooler"):
        PostgresDocumentRepository(POOLED, POOLED)


def test_repository_builders_do_not_fall_back_to_the_pooled_url():
    from app.auth.repository import build_repository
    from app.services.document_repo import build_document_repository

    with pytest.raises(MigrationError, match="DATABASE_URL_DIRECT is required"):
        build_repository(_settings(database_url_direct=""))
    with pytest.raises(MigrationError, match="DATABASE_URL_DIRECT is required"):
        build_document_repository(_settings(database_url_direct=""))


def test_production_builders_fail_closed_without_a_runtime_url():
    """Batch 3 G2 (Task 10): with no runtime URL (or only the placeholder from
    .env.example) production builders raise instead of silently constructing
    an in-memory repository."""
    from app.auth.repository import build_repository
    from app.services.document_repo import build_document_repository

    for dsn in ("", "postgresql://USER:PASSWORD@HOST:5432/DATABASE?sslmode=require"):
        with pytest.raises(AppError) as auth_exc:
            build_repository(_settings(database_url=dsn))
        assert auth_exc.value.code == "DATABASE_NOT_CONFIGURED"
        assert "USER:PASSWORD" not in str(auth_exc.value)

        with pytest.raises(AppError) as document_exc:
            build_document_repository(_settings(database_url=dsn))
        assert document_exc.value.code == "DATABASE_NOT_CONFIGURED"
        assert "USER:PASSWORD" not in str(document_exc.value)


def test_migration_script_has_no_pooled_fallback():
    text = (ROOT / "backend" / "scripts" / "migrate.py").read_text(encoding="utf-8")
    assert "resolve_migration_dsn" in text
    assert "settings.database_url_direct or settings.database_url" not in text


@pytest.mark.parametrize("dsn", MALFORMED_DSNS)
def test_malformed_direct_urls_raise_a_safe_migration_error(dsn):
    with pytest.raises(MigrationError) as excinfo:
        validate_migration_database_url(dsn, allow_local=False)
    message = str(excinfo.value)
    assert "malformed" in message.lower()
    assert "user:pass" not in message
    assert dsn not in message


@pytest.mark.parametrize("dsn", MALFORMED_DSNS)
def test_production_startup_reports_a_malformed_direct_url(dsn):
    problems = find_production_problems(_settings(database_url_direct=dsn))
    assert any("malformed" in problem.lower() for problem in problems)
    assert not any("user:pass" in problem for problem in problems)


def test_production_startup_reports_a_malformed_app_url():
    problems = find_production_problems(
        _settings(database_url="postgresql://user:pass@[bad/db?sslmode=require")
    )
    assert any(
        "DATABASE_URL" in problem and "malformed" in problem.lower() for problem in problems
    )
    assert not any("user:pass" in problem for problem in problems)


def _load_migrate_script():
    path = ROOT / "backend" / "scripts" / "migrate.py"
    spec = importlib.util.spec_from_file_location("documind_migrate_script", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_windows_event_loop_helper_selects_selector_policy(monkeypatch):
    module = _load_migrate_script()
    created = []
    selected = []

    class FakePolicy:
        pass

    def fake_factory():
        policy = FakePolicy()
        created.append(policy)
        return policy

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(module.asyncio, "WindowsSelectorEventLoopPolicy", fake_factory)
    monkeypatch.setattr(module.asyncio, "set_event_loop_policy", selected.append)

    assert module._select_windows_event_loop() is True
    assert selected == created
    assert len(created) == 1


def test_event_loop_helper_is_a_noop_on_linux(monkeypatch):
    module = _load_migrate_script()
    selected = []
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(module.asyncio, "set_event_loop_policy", selected.append)

    assert module._select_windows_event_loop() is False
    assert selected == []


def test_event_loop_helper_tolerates_missing_windows_policy(monkeypatch):
    module = _load_migrate_script()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delattr(module.asyncio, "WindowsSelectorEventLoopPolicy", raising=True)

    assert module._select_windows_event_loop() is False


def test_migration_cli_exits_cleanly_on_a_malformed_direct_url(monkeypatch, capsys):
    module = _load_migrate_script()
    malformed = "postgresql://user:pass@[bad/db?sslmode=require"
    monkeypatch.setattr(
        module, "get_settings", lambda: _settings(database_url_direct=malformed)
    )
    monkeypatch.setattr(sys, "argv", ["migrate.py"])

    exit_code = asyncio.run(module.main())

    output = capsys.readouterr()
    printed = output.out + output.err
    assert exit_code == 2
    assert "Migration refused" in output.out
    assert "malformed" in printed.lower()
    assert "user:pass" not in printed
    assert malformed not in printed
