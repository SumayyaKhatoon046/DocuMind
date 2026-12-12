"""Finding 6: runtime and migration URLs are validated consistently.

Both the canonical builders and the direct PostgreSQL constructors enforce the
same production rules. Nothing here opens a database connection.
"""
import pytest

from app.auth.repository import (
    MemoryAuthRepository,
    PostgresAuthRepository,
    build_repository,
)
from app.config import Settings, get_settings
from app.errors import AppError
from app.migrations import MigrationError
from app.services.document_repo import (
    MemoryDocumentRepository,
    PostgresDocumentRepository,
    build_document_repository,
)

POOLED = (
    "postgresql://user:pass@ep-example-pooler.us-east-2.aws.neon.tech/"
    "documind?sslmode=require"
)
DIRECT = (
    "postgresql://user:pass@ep-example.us-east-2.aws.neon.tech/"
    "documind?sslmode=require"
)
LOCAL = "postgresql://user:pass@localhost:5432/documind?sslmode=disable"
POOLED_NO_TLS = (
    "postgresql://user:pass@ep-example-pooler.us-east-2.aws.neon.tech/documind"
)
PLACEHOLDER = "postgresql://USER:PASSWORD@HOST:5432/DATABASE?sslmode=require"

CONSTRUCTORS = [PostgresAuthRepository, PostgresDocumentRepository]
BUILDERS = [build_repository, build_document_repository]


def _settings(**overrides):
    values = {
        "app_env": "production",
        "database_url": POOLED,
        "database_url_direct": DIRECT,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def _assert_safe(excinfo):
    message = str(excinfo.value)
    for marker in ("user:pass", "pass@", "postgresql://"):
        assert marker not in message


# --------------------------------------------------------------------------- constructors
@pytest.mark.parametrize("constructor", CONSTRUCTORS)
def test_direct_constructor_requires_the_pooled_runtime_url_in_production(constructor):
    with pytest.raises(MigrationError, match="pooled Neon runtime") as excinfo:
        constructor(DIRECT, DIRECT, is_production=True)
    _assert_safe(excinfo)


@pytest.mark.parametrize("constructor", CONSTRUCTORS)
def test_direct_constructor_requires_tls_in_production(constructor):
    with pytest.raises(MigrationError, match="sslmode=require") as excinfo:
        constructor(POOLED_NO_TLS, DIRECT, is_production=True)
    _assert_safe(excinfo)


@pytest.mark.parametrize("constructor", CONSTRUCTORS)
def test_direct_constructor_requires_a_dedicated_migration_url(constructor):
    with pytest.raises(MigrationError, match="DATABASE_URL_DIRECT") as excinfo:
        constructor(POOLED, "", is_production=True)
    _assert_safe(excinfo)


@pytest.mark.parametrize("constructor", CONSTRUCTORS)
def test_direct_constructor_rejects_a_pooled_migration_url(constructor):
    with pytest.raises(MigrationError, match="-pooler") as excinfo:
        constructor(POOLED, POOLED, is_production=True)
    _assert_safe(excinfo)


@pytest.mark.parametrize("constructor", CONSTRUCTORS)
def test_direct_constructor_preserves_local_development(constructor):
    repository = constructor(LOCAL, LOCAL, is_production=False)

    assert repository._dsn == LOCAL
    assert repository._migration_dsn == LOCAL


@pytest.mark.parametrize("constructor", CONSTRUCTORS)
def test_direct_constructor_cannot_bypass_production_settings(
    constructor, monkeypatch
):
    monkeypatch.setenv("APP_ENV", "production")
    get_settings.cache_clear()
    try:
        # is_production is omitted: the constructor must read it from Settings.
        with pytest.raises(MigrationError, match="pooled Neon runtime"):
            constructor(DIRECT, DIRECT)
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("constructor", CONSTRUCTORS)
def test_direct_constructor_rejects_malformed_urls_safely(constructor):
    with pytest.raises(MigrationError) as excinfo:
        constructor(
            "postgresql://user:pass@[bad/db?sslmode=require", DIRECT, is_production=True
        )
    assert "malformed" in str(excinfo.value).lower()
    _assert_safe(excinfo)


# --------------------------------------------------------------------------- builders
@pytest.mark.parametrize("builder", BUILDERS)
def test_builder_applies_production_runtime_policy(builder):
    with pytest.raises(AppError) as excinfo:
        builder(_settings(database_url=DIRECT))
    assert excinfo.value.code == "DATABASE_NOT_CONFIGURED"
    _assert_safe(excinfo)


@pytest.mark.parametrize("builder", BUILDERS)
def test_builder_requires_the_pooled_runtime_url_in_production(builder):
    with pytest.raises(AppError) as excinfo:
        builder(_settings(database_url=LOCAL))
    assert excinfo.value.code == "DATABASE_NOT_CONFIGURED"
    _assert_safe(excinfo)


@pytest.mark.parametrize("builder", BUILDERS)
def test_builder_validates_the_direct_migration_url(builder):
    with pytest.raises(MigrationError, match="-pooler") as excinfo:
        builder(_settings(database_url_direct=POOLED))
    _assert_safe(excinfo)


@pytest.mark.parametrize("builder", BUILDERS)
def test_builder_uses_the_process_local_store_only_without_a_url(builder):
    repository = builder(_settings(app_env="development", database_url="", database_url_direct=""))

    assert isinstance(repository, (MemoryAuthRepository, MemoryDocumentRepository))


@pytest.mark.parametrize("builder", BUILDERS)
def test_builder_uses_postgres_for_a_valid_local_development_url(builder):
    repository = builder(
        _settings(
            app_env="development",
            database_url=LOCAL,
            database_url_direct=LOCAL,
        )
    )

    assert isinstance(repository, (PostgresAuthRepository, PostgresDocumentRepository))


@pytest.mark.parametrize("builder", BUILDERS)
def test_builder_rejects_a_placeholder_in_development(builder):
    # Auth already refused this; the document builder must behave the same way so a
    # misconfigured environment can never silently fall back to volatile storage.
    with pytest.raises(AppError) as excinfo:
        builder(
            _settings(
                app_env="development",
                database_url=PLACEHOLDER,
                database_url_direct=LOCAL,
            )
        )
    assert excinfo.value.code == "DATABASE_NOT_CONFIGURED"
    _assert_safe(excinfo)


@pytest.mark.parametrize("builder", BUILDERS)
def test_builder_refuses_missing_database_url_in_production(builder):
    with pytest.raises(AppError) as excinfo:
        builder(_settings(database_url="", database_url_direct=DIRECT))
    assert excinfo.value.code == "DATABASE_NOT_CONFIGURED"
    _assert_safe(excinfo)
